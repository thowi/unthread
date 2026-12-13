#!/usr/bin/env bash
#
# refine.sh: PAID refinement pipeline (Phase B). Turns the free day-window
# threads (analyze.sh) into merged threads + topics:
#
#   thread             → reset to deterministic day-window threads (so merge's
#                        precondition holds and the run is idempotent)
#   disentangle        → split busy day-threads into their parallel conversations
#                        (LLM, cached in llm_artifacts, so free unless a day changed)
#   embed_threads      → one vector per thread (cached, only new/changed)
#   merge_threads      → stitch cross-day continuations (keeps every thread,
#                        however small: The thin tail is held out of TOPICS
#                        instead, in cluster_threads)
#   reply_threads      → move a reply into the thread of the message it answers
#                        (free, deterministic). Last step that changes membership,
#                        so everything below sees final threads.
#   embed_threads      → re-embed the merged threads (their content changed)
#   summarize_threads  → gist + adaptive recap per thread (LLM, cached)
#   cluster_threads    → thread vectors → topics + Gemini labels (fed the summaries)
#   suggest_interests  → those labels, deduped and filtered, become candidate
#                        interests (LLM, cached, and non-fatal)
#
# First, ungated: search_index → embed new passages of EVERY chat for search,
# then prune push_log.
#
# Costs a few cents of Gemini per run (embeddings are incremental/cached, labels
# are cached in llm_artifacts). Never automated: Run it by hand (or on a slower
# cadence) so the API spend stays visible per CLAUDE.md.
# Between runs, the sync path keeps touched chats fully refined: analyze.sh
# re-cuts them to day-windows and refine_scoped.sh re-runs disentangle/merge/
# embed/summarize for just those chats. This nightly full pass remains the
# corpus-wide reset + the only place topics re-cluster.
#
# Usage:
#   ./refine.sh [--db PATH] [--no-paid] [--if-changed]
#     --db PATH     operate on this DB instead of the repo default
#     --no-paid     embed sequentially with the free-tier throttle (default: --paid)
#     --if-changed  no-op (exit 0 before any work) unless an in-scope chat gained
#                   messages since the last completed refine: The change-gate the
#                   nightly VPS timer uses so quiet days cost nothing. When it does
#                   run, it is also CHAT-SCOPED: refine_gate.py names the chats
#                   whose message set moved since their last refine, and the whole
#                   thread→summarize chain runs --chats on just those (exact: A
#                   scoped pass is byte-identical for its chats, see thread.py /
#                   merge_threads.py). Clustering stays corpus-wide. A manual run
#                   without this flag is always a FULL unscoped pass (the escape
#                   hatch after retuning tau/window/day-cut) and refreshes the
#                   markers.
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"

DB=""; PAID="--paid"; IF_CHANGED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --db)         DB="${2:-}"; shift 2;;
    --no-paid)    PAID=""; shift;;
    --if-changed) IF_CHANGED=1; shift;;
    *) echo "refine.sh: unknown arg: $1" >&2; exit 2;;
  esac
done
DB_ARG=(); [ -n "$DB" ] && DB_ARG=(--db "$DB")

LOG="${UNTHREAD_LOG:-$HOME/Library/Logs/unthread.log}"
mkdir -p "$(dirname "$LOG")"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') refine: $*" | tee -a "$LOG"; }

# --- search index -----------------------------------------------------------
# Ahead of the gate, which only watches the THREADED chats: Search covers every
# chat, and a quiet night in the groups is not one in the 1:1s. Incremental
# (only new or changed passages are paid for, cents a night) and non-fatal: A
# failed index costs the night its fresh vectors, not its threads.
uv run search_index.py "${DB_ARG[@]}" || log "WARN: search index not refreshed"

DB_PATH="${DB:-$HERE/unthread.db}"

# Bound the push diagnostics (db/schema.sql push_log) to PUSH_LOG_KEEP_DAYS.
# Ahead of the gate too, so a quiet night still prunes. Non-fatal: A missed
# prune only keeps old rows a day longer.
uv run python -c '
import sqlite3, sys, time, config
if config.PUSH_LOG_KEEP_DAYS > 0:
    with sqlite3.connect(sys.argv[1], timeout=config.DB_BUSY_TIMEOUT_S) as c:
        c.execute("DELETE FROM push_log WHERE ts < ?",
                  (int(time.time()) - config.PUSH_LOG_KEEP_DAYS * 86400,))
' "$DB_PATH" || log "WARN: push_log not pruned"

# --- change-gate ------------------------------------------------------------
# Signature of the in-scope message state = COUNT + newest ingested_at over
# messages in in-scope chats (scope is already current: The free analyze.sh runs
# on every sync/commit before refine). It changes exactly when an in-scope chat
# gains messages (or a chat crosses the scope threshold). Captured BEFORE the run
# so a sync landing mid-refine isn't marked processed, and persisted only on a
# successful run (set -e aborts first otherwise), so --if-changed can skip until
# there's genuinely new work. The heavy steps are already cached, so a skip mostly
# saves the fixed per-run cost + churn. The gate makes a nightly timer free on
# quiet days.
SIG_FILE="${DB_PATH}.refine-sig"
_sig() {
  sqlite3 "$DB_PATH" "SELECT COUNT(*)||':'||COALESCE(MAX(m.ingested_at),'') \
    FROM messages m JOIN chats c ON c.chat_id=m.chat_id WHERE c.in_scope=1;" 2>/dev/null || true
}
START_SIG="$(_sig)"
if [ "$IF_CHANGED" = 1 ] && [ -n "$START_SIG" ] && [ -f "$SIG_FILE" ] \
   && [ "$START_SIG" = "$(cat "$SIG_FILE" 2>/dev/null || true)" ]; then
  log "no in-scope changes since last refine: Skipping (sig $START_SIG)"
  exit 0
fi

# Snapshot the current good DB before this run resets threads (keep newest per day).
"$HERE/backup_db.sh" ${DB:+"$DB"} || true

# --- per-chat scope (only for --if-changed, i.e. the nightly timer) ----------
# refine_gate.py prints the chats this run must touch and snapshots every chat's
# signature up front (committed only after a successful run, so a sync landing
# mid-refine is never marked processed). An empty list here despite the run-level
# gate firing means the two signatures disagree: Fall back to a full pass, which
# is always correct.
SNAP="$(mktemp)"; trap 'rm -f "$SNAP"' EXIT
SCOPE_CSV="$(uv run refine_gate.py "${DB_ARG[@]}" begin --snapshot "$SNAP")"
CHATS_ARG=()
if [ "$IF_CHANGED" = 1 ] && [ -n "$SCOPE_CSV" ]; then
  CHATS_ARG=(--chats "$SCOPE_CSV")
  log "scoped to $(awk -F, '{print NF}' <<<"$SCOPE_CSV") changed chat(s)"
fi

# Snapshot the corpus counts after each step into pipeline_steps, so "the thread
# count moved by 1123 overnight: Normal or a bug?" is a query against history
# instead of a guess. Read-only and best-effort: Never abort the run. See
# `uv run pipeline_log.py --report`.
RUN_ID="$(date +%s)"
mark() { uv run pipeline_log.py "${DB_ARG[@]}" --pipeline refine --run-id "$RUN_ID" --step "$1" || true; }

log "start (thread → disentangle → embed → merge → reply → embed → summarize → cluster)"
mark start
uv run thread.py "${DB_ARG[@]}" "${CHATS_ARG[@]}";              mark thread
# --archived-from-cache: The nightly must never pay for a full re-pass. thread.py
# above re-cuts every day from scratch, so a model or prompt change would put all
# ~1350 busy days back on the paid path, and ~81% of them are archived history
# nobody opens. Those keep the split they already have. A deliberate re-pass is
# this same command run by hand WITHOUT the flag.
uv run disentangle.py "${DB_ARG[@]}" "${CHATS_ARG[@]}" \
    --archived-from-cache;                                      mark disentangle
uv run embed_threads.py "${DB_ARG[@]}" "${CHATS_ARG[@]}" $PAID; mark embed
uv run merge_threads.py "${DB_ARG[@]}" "${CHATS_ARG[@]}";       mark merge
uv run reply_threads.py "${DB_ARG[@]}" "${CHATS_ARG[@]}";       mark reply
uv run embed_threads.py "${DB_ARG[@]}" "${CHATS_ARG[@]}" $PAID; mark embed2
uv run summarize_threads.py "${DB_ARG[@]}" "${CHATS_ARG[@]}";   mark summarize
uv run cluster_threads.py "${DB_ARG[@]}";                       mark cluster

# Mirror the fresh cluster labels into candidate interests. Deliberately not
# fatal: Every paid step above has already committed by this point, and a failed
# triage call (or a missing key) should cost the run its suggestions, not its
# threads. The tier keeps whatever it had.
uv run suggest_interests.py "${DB_ARG[@]}" || log "WARN: suggestions not refreshed"
mark suggest

# Keep the planner statistics tracking the data. This run re-cut every thread and
# rewrote thread_topics, so the distributions ANALYZE recorded are now stale.
# `optimize` is the incremental form: It re-analyzes only tables that changed
# enough to matter, so it is cheap on a quiet night. See docs/query-performance.md.
sqlite3 "$DB_PATH" "PRAGMA optimize;" || log "WARN: PRAGMA optimize failed (stale planner stats)"
log "done"

# Persist the pre-run signatures (run-level marker + per-chat table) so later
# --if-changed runs skip until a chat genuinely gains messages. Always written
# (even for a manual full run) so both markers track the last completed refine.
[ -n "$START_SIG" ] && printf '%s\n' "$START_SIG" > "$SIG_FILE" || true
uv run refine_gate.py "${DB_ARG[@]}" commit --snapshot "$SNAP" \
  || log "WARN: refine_gate commit failed (next nightly re-refines all chats)"

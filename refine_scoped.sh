#!/usr/bin/env bash
#
# refine_scoped.sh: The PAID refine chain for ONLY the given chats, on the live
# sync path (successor of embed_scoped.sh, which ran just the embed step).
#
# Why: The free sync pass (analyze.sh --chats) resets a touched chat to coarse
# day-window threads, and until this existed the nightly refine.sh was the only
# thing that re-split (disentangle) and re-stitched (merge) them, so the chats
# being actively used always showed the WORST threading. This runs the same
# steps, scoped, seconds after the sync, so a touched chat never regresses.
# Scoping is exact, not approximate: Disentangle decides per chat-day and merge
# never crosses chats, so a scoped run produces the same threads for these chats
# as a full pass would (thread.py documents the same property).
#
# Cost per run is tiny: Disentangle only calls the LLM for a changed BUSY day
# (>= DISENTANGLE_MIN_MSGS, ~20 such chat-days/month in this corpus), merge is
# deterministic, embeddings and summaries are content-hash cached. Topic
# clustering stays in the nightly refine.sh: K-means needs the whole corpus.
#
# Exists as a script (rather than api/ingest.py shelling `uv` per step) for the
# same reason analyze.sh/refine.sh do: It fixes PATH so `uv` is found regardless
# of the caller's (systemd) environment.
#
# Usage: refine_scoped.sh --db PATH --chats CSV [--no-paid]
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
. "$HERE/step_timing.sh"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"

DB=""; CHATS=""; PAID="--paid"
while [ $# -gt 0 ]; do
  case "$1" in
    --db)      DB="${2:-}"; shift 2;;
    --chats)   CHATS="${2:-}"; shift 2;;
    --no-paid) PAID=""; shift;;
    *) echo "refine_scoped.sh: unknown arg: $1" >&2; exit 2;;
  esac
done

# Nothing to do without a chat scope: Never fall back to a full-corpus refine
# here (that's refine.sh's job). A scopeless call would be an expensive surprise.
if [ -z "$CHATS" ]; then
  echo "refine_scoped.sh: no --chats given; nothing to refine" >&2
  exit 0
fi

DB_ARG=(); [ -n "$DB" ] && DB_ARG=(--db "$DB")

# Same order as refine.sh, minus thread.py (the sync's analyze.sh just re-cut
# these chats to day-windows: Merge's precondition) and minus clustering.
# reply_threads is what makes a reply you just sent land in the thread it answers
# within one sync, instead of waiting for the nightly refine.
step disentangle uv run disentangle.py "${DB_ARG[@]}" --chats "$CHATS"
step embed_threads uv run embed_threads.py "${DB_ARG[@]}" --chats "$CHATS" $PAID
step merge_threads uv run merge_threads.py "${DB_ARG[@]}" --chats "$CHATS"
step reply_threads uv run reply_threads.py "${DB_ARG[@]}" --chats "$CHATS"
step embed2 uv run embed_threads.py "${DB_ARG[@]}" --chats "$CHATS" $PAID
step summarize_threads uv run summarize_threads.py "${DB_ARG[@]}" --chats "$CHATS"

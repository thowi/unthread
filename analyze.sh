#!/usr/bin/env bash
#
# analyze.sh: Near-deterministic analysis pass over unthread.db.
#
# Brings the DB up to date after a fresh WhatsApp export:
#   migrate           → apply any additive schema changes (idempotent)
#   ingest            → upsert new messages from the per-chat JSON
#   contacts          → resolve sender LIDs/numbers to names from the backup
#   scope             → recompute which chats are large groups (in_scope)
#   thread            → rebuild day-window threads for in-scope chats
#   summarize         → gist + recap per day-thread (Gemini Flash-Lite, cached)
#   cache_media       → transcode new in-scope media into the preview cache
#   prune_media       → drop cached media older than the retention window
#
# Idempotent, runs in seconds, safe after every backup: A failure here never
# touches raw data (re-ingested next run). Every step is FREE and deterministic
# EXCEPT summarize, the one paid step kept here. Why here and not only in
# refine.sh: The app displays DAY-threads, which thread.py rebuilds on every sync,
# so their summaries must be (re)applied on every pass: Else a recently-active
# chat shows no summary between the nightly refines. It's the cheapest Gemini pass
# (Flash-Lite) and CACHED by thread content-hash, so it only spends on genuinely
# new/changed threads. Unchanged threads re-apply their cached summary for free,
# and with no API key it applies cache hits only. The HEAVIER paid passes
# (embed_threads.py, disentangle.py, the merge/topic-label steps) stay out of
# this script so its cost stays visible per CLAUDE.md: refine.sh runs them
# corpus-wide nightly, and the wa-web sync path follows this pass with
# refine_scoped.sh for just the touched chats. See docs/threading-design.md
# for when this two-place summarize could collapse to one.
#
# Usage:
#   ./analyze.sh [--source DIR] [--db PATH] [--source-type ios|wa-web] [--no-media]
#                [--chats CSV] [--no-backup] [--no-contacts]
#     --source DIR        per-chat JSON dir passed to ingest (default: Its own default)
#     --db PATH           operate on this DB instead of the repo default
#     --source-type TYPE  ios (default) | wa-web: Passed through to ingest.py. wa-web
#                         payloads (the live bridge) have no iOS Z_PK and dedup
#                         on (chat_id,from_me,key_id).
#     --no-media          skip the media cache/prune steps (wa-web sends no media)
#     --chats CSV         re-thread AND re-summarize ONLY these comma-separated
#                         chat_ids (scoped mode). An incremental wa-web sync passes
#                         the handful of chats it touched so thread.py + summarize
#                         rebuild just those, not all in-scope chats: The dominant
#                         cost of a sync. See thread.py / summarize_threads.py.
#     --no-backup         skip the pre-run DB snapshot. Used by frequent wa-web syncs:
#                         the snapshot is ~the whole DB and backup_db.sh keeps only 3,
#                         so snapshotting on every sync would both thrash disk and
#                         rotate the daily phone snapshots out. wa-web ingest is
#                         upsert-only + scoped, and the phone path still snapshots.
#     --no-contacts       skip contact-name resolution. The name map only changes when
#                         the phone uploads fresh WhatsApp DBs, so re-reading them on
#                         every wa-web sync is wasted work. New senders resolve on the
#                         next phone-path run (raw ids until then, as already documented).
#     --scope-only        recompute chats.in_scope and stop. The wa-web endpoint uses
#                         this when a group's metadata changed (announce toggled) but
#                         no messages arrived: Scope is the one thing that has to be
#                         re-derived, and running the whole pipeline for it would
#                         re-thread and re-summarize the entire corpus for nothing.
#                         Free, one UPDATE, migrate-guarded like every other path.
#     --ingest-only       migrate + ingest, then stop. The wa-web endpoint runs this
#                         under the lock and answers the bridge, then threads the
#                         changed chats in the background (--skip-ingest).
#     --changed-out PATH  passed to ingest.py: Write the JSON list of chat_ids that
#                         got a new or changed message row.
#     --skip-ingest       everything after ingest (merge_lid_chats, scope, thread,
#                         summarize, ...). Pair with --chats for the changed chats.
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
. "$HERE/step_timing.sh"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"

SOURCE=""; DB=""; SOURCE_TYPE="ios"; MEDIA=1; CHATS=""; BACKUP=1; CONTACTS=1
SCOPE_ONLY=0; INGEST_ONLY=0; SKIP_INGEST=0; CHANGED_OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --source)      SOURCE="${2:-}"; shift 2;;
    --db)          DB="${2:-}"; shift 2;;
    --source-type) SOURCE_TYPE="${2:-}"; shift 2;;
    --no-media)    MEDIA=0; shift;;
    --chats)       CHATS="${2:-}"; shift 2;;
    --no-backup)   BACKUP=0; shift;;
    --no-contacts) CONTACTS=0; shift;;
    --scope-only)  SCOPE_ONLY=1; shift;;
    --ingest-only) INGEST_ONLY=1; shift;;
    --skip-ingest) SKIP_INGEST=1; shift;;
    --changed-out) CHANGED_OUT="${2:-}"; shift 2;;
    *) echo "analyze.sh: unknown arg: $1" >&2; exit 2;;
  esac
done
DB_ARG=(); [ -n "$DB" ] && DB_ARG=(--db "$DB")

LOG="${UNTHREAD_LOG:-$HOME/Library/Logs/unthread.log}"
mkdir -p "$(dirname "$LOG")"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') analyze: $*" | tee -a "$LOG"; }

# Scope-only: Re-derive chats.in_scope and stop. Nothing here ingests or rewrites
# message rows, so it needs no snapshot and no lock beyond the caller's.
if [ "$SCOPE_ONLY" = 1 ]; then
  log "scope-only"
  step migrate uv run migrate.py "${DB_ARG[@]}"
  step scope uv run scope.py "${DB_ARG[@]}"
  exit 0
fi

# Snapshot the current good DB before this run re-threads/rescores (keep newest 3).
# No-ops on a fresh/empty DB (size-guarded), so a rebuild won't evict good backups.
# Skipped for frequent wa-web syncs (--no-backup) so they don't rotate out the
# daily phone snapshots. The phone path still snapshots before it mutates.
if [ "$BACKUP" = 1 ]; then
  "$HERE/backup_db.sh" ${DB:+"$DB"} || true
fi

# Build the step summary without a `steps=$(...)` assignment: Under `set -e` a
# command substitution whose last command is a *false* test (e.g. [ "$MEDIA" = 1 ]
# when MEDIA=0) aborts the script. As a `log` argument the substitution's exit
# status is ignored, so this stays safe.
# Snapshot the corpus counts after each step into pipeline_steps, so a surprising
# swing (threads, marks, paid LLM calls) can be attributed to a step instead of
# guessed at. Read-only and best-effort: Never abort the run. Only for FULL runs,
# a scoped sync (--chats) touches a handful of chats many times a day and would
# bury the runs worth comparing. See `uv run pipeline_log.py --report`.
RUN_ID="$(date +%s)"
mark() {
  if [ -z "$CHATS" ]; then
    uv run pipeline_log.py "${DB_ARG[@]}" --pipeline analyze --run-id "$RUN_ID" --step "$1" || true
  fi
}

log "start (migrate → ingest[$SOURCE_TYPE]$([ "$CONTACTS" = 1 ] && echo ' → contacts' || true) → scope → thread$([ -n "$CHATS" ] && echo ' (scoped)' || true) → summarize$([ "$MEDIA" = 1 ] && echo ' → cache_media → prune_media' || true))"
step migrate uv run migrate.py "${DB_ARG[@]}"
mark start
if [ "$SKIP_INGEST" = 0 ]; then
  step ingest uv run ingest.py "${DB_ARG[@]}" ${SOURCE:+--source "$SOURCE"} --source-type "$SOURCE_TYPE" \
    ${CHANGED_OUT:+--changed-out "$CHANGED_OUT"}
  mark ingest
fi
if [ "$INGEST_ONLY" = 1 ]; then
  log "done (ingest only)"
  exit 0
fi
# On the VPS there's no iOS backup to reconstruct. The uploader drops the two
# WhatsApp DBs in $UNTHREAD_WA_DIR and contacts.py reads them directly. Unset
# on the Mac → contacts.py falls back to the local iOS backup finder.
if [ "$CONTACTS" = 1 ]; then
  CONTACTS_ARG=()
  [ -n "${UNTHREAD_WA_DIR:-}" ] && CONTACTS_ARG=(--wa-dir "$UNTHREAD_WA_DIR")
  step contacts uv run contacts.py "${DB_ARG[@]}" "${CONTACTS_ARG[@]}"
  # Recover the full stanza id (exporter truncates key_id to 17 chars) from the
  # same ChatStorage.sqlite, so outbound replies/reactions can address messages.
  # Best-effort + idempotent. Reuses the contacts wa-dir/backup resolution.
  step repair_stanza_ids uv run repair_stanza_ids.py "${DB_ARG[@]}" "${CONTACTS_ARG[@]}" \
    || log "WARN: stanza-id repair failed (send-reply falls back to plain quote)"
fi
# Reconcile any @lid 1:1 chat that split from its phone-number chat (a live
# message captured under a LID before the bridge learned its PN: See
# docs/lid-dedup.md). Re-keys the @lid messages onto the PN chat and deletes the
# emptied @lid chat. Idempotent + best-effort: Reads the bridge's whatsmeow
# session DB (LID<->PN map). A no-op when that DB is absent (the Mac) or no @lid
# chat maps to an existing PN chat. Runs before scope/thread so moved messages
# thread under the PN chat.
step merge_lid_chats uv run merge_lid_chats.py "${DB_ARG[@]}" \
  || log "WARN: LID chat merge failed (duplicate @lid chats left as-is)"
step scope uv run scope.py "${DB_ARG[@]}"
mark scope
step thread uv run thread.py "${DB_ARG[@]}" ${CHATS:+--chats "$CHATS"}
mark thread

# Summarize the day-threads so cards/drill-down show a gist, not a raw first
# message. The one paid step here (see header): Cheapest Gemini pass (Flash-Lite),
# CACHED by content-hash, so unchanged threads re-apply for free and only new/
# changed ones spend. No API key ⇒ cache hits only. Scoped to --chats on syncs.
# Soft-failure: A summarize error must not abort the free pass (cards just fall
# back to the first-message preview until the next run / refine fills them in).
step summarize_threads uv run summarize_threads.py "${DB_ARG[@]}" ${CHATS:+--chats "$CHATS"} \
  || log "WARN: summarize failed (thread cards fall back to first-message preview)"
mark summarize

# Keep the preview-quality media cache current: Transcode any newly-ingested
# in-scope media, then purge cached files whose message aged past the retention
# window. Both are free (local ffmpeg/Pillow, no API) and idempotent. Media isn't
# core to the app working, so a failure here is soft: The server falls back to
# MEDIA_ROOT for uncached media and just skips the placeholder for pruned files.
if [ "$MEDIA" = 1 ]; then
  step cache_media uv run cache_media.py "${DB_ARG[@]}" || log "WARN: cache_media failed (app falls back to MEDIA_ROOT)"
  step prune_media uv run prune_media.py "${DB_ARG[@]}" || log "WARN: prune_media failed (stale cache files kept)"
fi
log "done"

#!/usr/bin/env bash
#
# backup_db.sh: Snapshot unthread.db to backups/ before a DB-mutating run.
#
# Wired into the top of analyze.sh and refine.sh (the "good moments": Right
# before a run rewrites threads/topics/embeddings). Guarantees there is always a
# recent, consistent copy to restore from if a run goes wrong, or if a
# fat-fingered `rm` lands. (See the 2026-07-06 incident: A persisted `cd web/src`
# made a later relative `sqlite3 unthread.db` create an empty phantom DB, which
# was misread as data loss, the real DB was then deleted by hand. A pre-run
# snapshot would have made that a one-line restore instead of a full rebuild.)
#
# Uses sqlite3 '.backup', which produces a consistent copy even while the DB is
# live in WAL mode. Retention keeps the **newest snapshot per calendar day, for
# the last $KEEP_DAYS days** (not the newest N runs). This decouples retention
# from run *frequency*: Many re-runs in one day (e.g. tuning refine.sh, or a
# burst that errored) collapse to that day's latest pre-run snapshot instead of
# evicting older days, so you can still roll back several days to a known-good
# state. Override the window with UNTHREAD_BACKUP_KEEP_DAYS.
#
# Refuses to snapshot a suspiciously small DB (< MIN_BYTES) so a truncated/empty
# DB can never rotate a good backup out of the keep-window: The exact failure
# mode that turned a phantom into a real loss.
#
# Also copies the Web Push signing key (vapid.json) sitting beside the DB, which
# is not in the DB and cannot be regenerated without silencing every browser
# already subscribed.
#
# Usage: ./backup_db.sh [DB_PATH]     (default: This repo's unthread.db)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DB="${1:-$HERE/unthread.db}"
# Snapshot dir defaults to repo backups/, but is overridable so a test run against
# a throwaway DB copy can't rotate the real snapshots out of the keep-window.
DIR="${UNTHREAD_BACKUP_DIR:-$HERE/backups}"
KEEP_DAYS="${UNTHREAD_BACKUP_KEEP_DAYS:-3}"   # keep the newest snapshot per day, this many days back
MIN_BYTES=1000000   # ~1 MB. A real DB is ~100 MB; this guards against empty-DB eviction.

if [ ! -f "$DB" ]; then
  echo "backup_db: no DB at $DB, nothing to back up"
  exit 0
fi

sz=$(stat -f%z "$DB" 2>/dev/null || stat -c%s "$DB" 2>/dev/null || echo 0)
if [ "${sz:-0}" -lt "$MIN_BYTES" ]; then
  echo "backup_db: $DB is only ${sz} bytes (< ${MIN_BYTES}), refusing to back up so it cannot evict a good snapshot"
  exit 0
fi

mkdir -p "$DIR"
DEST="$DIR/unthread-$(date +%Y%m%d-%H%M%S).db"
sqlite3 "$DB" ".backup '$DEST'"
echo "backup_db: snapshot -> $DEST ($(du -h "$DEST" | cut -f1))"

# The Web Push signing key rides along. It is not in the DB and it is not
# regenerable: Minting a new one leaves every already-subscribed browser silently
# unable to receive anything, with no error anywhere to say why (push.py). One
# copy, not a timestamped series: The key never changes, so a history of it is
# noise. Mirrors config.py's default location, and its override.
VAPID="${VAPID_KEY_PATH:-$(dirname "$DB")/vapid.json}"
if [ -f "$VAPID" ]; then
  cp "$VAPID" "$DIR/vapid.json"
  chmod 600 "$DIR/vapid.json"
  echo "backup_db: vapid key -> $DIR/vapid.json"
fi

# Rotate: Keep the newest snapshot for each of the last $KEEP_DAYS days. Delete
# older-same-day snapshots and anything beyond that window. Snapshot filenames
# encode the timestamp (unthread-YYYYMMDD-HHMMSS.db), so a reverse *name* sort
# is chronological (newest first) independent of file mtimes. Kept bash-3.2-safe
# (no associative arrays) since macOS's default bash runs this too.
snaps="$(ls -1 "$DIR"/unthread-*.db 2>/dev/null | sort -r || true)"
_day() { local b; b="$(basename "$1")"; b="${b#unthread-}"; echo "${b%%-*}"; }

# The $KEEP_DAYS most-recent distinct days that have a snapshot.
allowed=""; n=0
while IFS= read -r f; do
  [ -z "$f" ] && continue
  day="$(_day "$f")"
  case " $allowed " in
    *" $day "*) : ;;                                  # day already picked
    *) [ "$n" -lt "$KEEP_DAYS" ] && { allowed="$allowed $day"; n=$((n + 1)); } ;;
  esac
done <<EOF
$snaps
EOF

# Keep the first (newest) snapshot of each allowed day. Prune everything else.
kept=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  day="$(_day "$f")"
  keep=0
  case " $allowed " in *" $day "*)
    case " $kept " in
      *" $day "*) : ;;                                # already kept this day's newest
      *) keep=1; kept="$kept $day" ;;
    esac ;;
  esac
  [ "$keep" -eq 0 ] && rm -f "$f" && echo "backup_db: pruned old snapshot $f"
done <<EOF
$snaps
EOF

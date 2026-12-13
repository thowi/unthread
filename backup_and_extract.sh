#!/usr/bin/env bash
#
# backup_and_extract.sh: Back up the iPhone over WiFi, then extract WhatsApp.
#
# One command replaces the manual "Finder → Back Up Now → run extractor" flow:
#   1. device backup via idevicebackup2 (over WiFi, -n), incremental after the
#      first run, into BACKUP_DIR/<UDID>
#   2. WhatsApp extraction via whatsapp-chat-exporter into WA_OUTPUT
#
# Post-cutover (2026-07-10) the VPS is the sole live store: The Mac backs up and
# extracts, but no longer keeps/serves a local DB (local analysis is off by
# default, re-enable with --analyze). The VPS no longer takes phone exports.
#
# Run by hand, whenever the archive needs what the bridge cannot see: Media and
# history from before it was live. There is no schedule (the daily launchd agent
# was retired 2026-08-23). It still guards itself: Checks the phone is actually
# reachable, guards free disk, retries transient WiFi errors, takes a lock, and
# never deletes data.
#
set -euo pipefail

# --- defaults (override via flags) -----------------------------------------
UDID="00008120-000C199A0AF8A01E"
BACKUP_DIR="$HOME/Backup/iPhone"
WA_OUTPUT="$HOME/My Drive/Backup/WhatsApp"
MIN_FREE_GB=20            # abort the backup if less than this is free
                          # (a full backup is ~16G, incrementals need little)
NETWORK=1                 # 1 = WiFi (-n); 0 = USB
MAX_TRIES=5              # retries for transient "Mux error -8"
EXTRACT=1                # 1 = run the WhatsApp extraction after the backup
ANALYZE=0                # 1 = run the deterministic analysis after extract
                          #     (ingest → scope → thread → summarize, free except
                          #     summarize, which costs cents and is cached).
                          #     Off by default: The VPS is the sole live store now
                          #     (cutover 2026-07-10), so the Mac only backs up +
                          #     extracts. Re-enable with --analyze if you want a
                          #     local DB again (e.g. to serve the app here).
BACKUP=1                  # 1 = run the device backup (0 = extract-only)
PROMPT=1                  # 1 = ask on the Mac before backing up (so you can
                          #     unlock the phone: WiFi backup drops if it locks)
PROMPT_TIMEOUT=120        # seconds to wait for the confirmation dialog

STATE_DIR="$HOME/.local/state/unthread"
LOG="$HOME/Library/Logs/unthread.log"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]
  -u UDID         device UDID (default: $UDID)
  -b DIR          backup directory (default: $BACKUP_DIR)
  -o DIR          WhatsApp output directory (default: $WA_OUTPUT)
  --usb           use USB instead of WiFi
  --no-extract    only back up, skip the WhatsApp extraction
  --analyze       also run the local ingest→scope→thread analysis (off since the
                  VPS cutover; use this to rebuild/serve a local DB)
  --extract-only  skip the backup, just re-extract from the existing backup
  --min-free GB   minimum free space required to back up (default: $MIN_FREE_GB)
  -y, --yes       skip the "ready to back up?" Mac prompt (non-interactive)
  -h, --help      show this help

WiFi backup needs the phone UNLOCKED and AWAKE the whole time, or it aborts
(mobilebackup2 -4). The prompt is your cue to unlock it; keep it on a charger.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    -u) UDID="$2"; shift 2;;
    -b) BACKUP_DIR="$2"; shift 2;;
    -o) WA_OUTPUT="$2"; shift 2;;
    --usb) NETWORK=0; shift;;
    --no-extract) EXTRACT=0; shift;;
    --analyze) ANALYZE=1; shift;;
    --no-analyze) ANALYZE=0; shift;;
    --extract-only) BACKUP=0; PROMPT=0; shift;;
    --min-free) MIN_FREE_GB="$2"; shift 2;;
    -y|--yes) PROMPT=0; shift;;
    -h|--help) usage; exit 0;;
    *) echo "unknown option: $1" >&2; usage; exit 2;;
  esac
done

# Homebrew (idevice* tools) and uv must be on PATH.
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"

mkdir -p "$STATE_DIR" "$(dirname "$LOG")" "$BACKUP_DIR"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOG"; }
notify() { osascript -e "display notification \"$2\" with title \"$1\"" >/dev/null 2>&1 || true; }
fail() { log "ERROR: $*"; notify "WhatsApp backup failed" "$*"; exit 1; }

NET_FLAG=""; [ "$NETWORK" = 1 ] && NET_FLAG="-n"
TODAY="$(date '+%Y-%m-%d')"

# --- single-instance lock ---------------------------------------------------
LOCK="$STATE_DIR/lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  log "another run is in progress ($LOCK): Exiting"
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

if [ "$BACKUP" = 1 ]; then
# --- confirm FIRST, so the prompt is your cue to wake + unlock the phone -----
# The phone is asleep most of the time, and WiFi backup aborts (mobilebackup2
# -4) if it locks/sleeps mid-transfer. If we probed for reachability first we'd
# almost always find it asleep and exit before ever prompting. So the dialog
# comes first: It's the nudge to wake the phone. Only after you click "Back up"
# do we check reachability and start. Times out quietly if you're away.
if [ "$PROMPT" = 1 ]; then
  log "asking the user to wake + unlock the phone..."
  # osascript exits non-zero on Cancel (-128) or timeout. The `|| answer=""`
  # keeps that from tripping `set -e` so we can handle it gracefully below.
  # No `default button`: A stray Return/Escape, e.g. while you're typing in
  # another app: Shouldn't trigger it. You must actually click a button.
  answer="$(osascript <<OSA 2>/dev/null
display dialog "Back up iPhone now?

• Unlock the phone and keep it awake (Wi-Fi backup aborts if it locks).
• A passcode prompt appears on the phone ~10-15s in: Confirm it." \
  with title "unthread" buttons {"Not now", "Backup now"} \
  with icon note giving up after $PROMPT_TIMEOUT
button returned of result
OSA
)" || answer=""
  case "$answer" in
    "Backup now")
      # brief grace period so the unlock + keep-awake actually takes effect
      sleep 3 ;;
    *)
      # empty = dialog timed out or was dismissed
      log "prompt timed out or was dismissed (answer='${answer:-}'), exiting"
      exit 0 ;;
  esac
fi

# --- is the phone reachable? (discovery + a real lockdown handshake) --------
# Checked AFTER the prompt: By now you've had a chance to wake it. Retries cover
# WiFi discovery lag right after unlock.
reachable() {
  idevice_id $NET_FLAG 2>/dev/null | grep -q "$UDID" || return 1
  ideviceinfo $NET_FLAG -u "$UDID" -k ProductVersion >/dev/null 2>&1
}
log "checking phone $UDID ($([ "$NETWORK" = 1 ] && echo WiFi || echo USB))..."
ok=0
for i in $(seq 1 "$MAX_TRIES"); do
  if reachable; then ok=1; break; fi
  log "  not reachable yet (attempt $i/$MAX_TRIES), retrying..."
  sleep 10
done
if [ "$ok" != 1 ]; then
  # If we prompted, the user engaged and expects a backup: Tell them it didn't
  # happen instead of failing silently. On the non-interactive path (-y) there's
  # no one watching, so stay quiet as before.
  if [ "$PROMPT" = 1 ]; then
    log "phone still not reachable after the unlock prompt: Giving up this run"
    notify "WhatsApp backup" "Couldn't reach the phone: Make sure it's unlocked and on Wi-Fi."
  else
    log "phone not reachable: Exiting quietly"
  fi
  exit 0
fi
log "phone reachable (iOS $(ideviceinfo $NET_FLAG -u "$UDID" -k ProductVersion 2>/dev/null))"

# --- free-space guard -------------------------------------------------------
FREE_GB="$(df -g "$BACKUP_DIR" | awk 'NR==2 {print $4}')"
log "free space at backup target: ${FREE_GB}G (need >= ${MIN_FREE_GB}G)"
[ "${FREE_GB:-0}" -ge "$MIN_FREE_GB" ] || fail "only ${FREE_GB}G free, need ${MIN_FREE_GB}G"

# --- backup (retry transient Mux errors) ------------------------------------
# idevicebackup2 streams a \r progress bar. Keep it out of the main log (it
# floods to 100s of KB). Capture each attempt to a transcript and, on failure,
# log only the tail so the cause (e.g. "mobilebackup2 -4") is still visible.
log "starting backup -> $BACKUP_DIR/$UDID"
TRANSCRIPT="$STATE_DIR/last-backup.transcript"
backup_ok=0
for i in $(seq 1 "$MAX_TRIES"); do
  if idevicebackup2 $NET_FLAG -u "$UDID" backup "$BACKUP_DIR" >"$TRANSCRIPT" 2>&1; then
    backup_ok=1; break
  fi
  log "  backup attempt $i/$MAX_TRIES failed: $(grep -aiE 'error|abort' "$TRANSCRIPT" | tail -1)"
  sleep 30
done
[ "$backup_ok" = 1 ] || fail "backup failed after $MAX_TRIES attempts (see $TRANSCRIPT)"
log "backup complete"
else
  log "skipping backup (--extract-only)"
fi

# --- WhatsApp extraction ----------------------------------------------------
# A single combined JSON (keyed by JID) is the canonical analysis format.
# --Avoid-encoding-json keeps emoji/umlauts human-readable instead of \uXXXX.
if [ "$EXTRACT" = 1 ]; then
  [ -f "$BACKUP_DIR/$UDID/Manifest.db" ] || fail "no backup at $BACKUP_DIR/$UDID (Manifest.db missing)"
  mkdir -p "$WA_OUTPUT"
  log "extracting WhatsApp (single JSON) -> $WA_OUTPUT"
  # CRITICAL: The exporter extracts the WhatsApp files (ChatStorage.sqlite +
  # media) from the backup into "$WA_OUTPUT/AppDomain…WhatsApp…/" and, on a
  # repeat run, prints "WhatsApp directory already exists, skipping" and REUSES
  # that whole directory instead of re-extracting the fresh backup. That
  # silently froze the export at 2026-05-03 even though the backup had newer
  # messages (the DB then faithfully mirrored the stale JSON: No data was lost,
  # just never re-extracted). The skip guard is the *directory's existence*, so
  # remove it entirely to force a clean re-extract every run. Re-extraction is
  # cheap (~16s for ~27k files) and the backup is the source of truth, so the
  # briefly-absent media is rebuilt immediately.
  find "$WA_OUTPUT" -maxdepth 1 -type d -name 'AppDomain*WhatsApp*' -exec rm -rf {} + \
    2>/dev/null || true
  # Emit ONE combined JSON keyed by JID: Deliberately NOT --per-chat. --per-chat
  # names one file per chat *display name*, so any two sessions sharing a name
  # collide and one silently overwrites the other: A contact's @status vs their
  # conversation when the status is newer (upstream issue #201), or two
  # contacts/groups with the same name (e.g. two "Martin Vogel", two "Bergli"
  # groups). That silently dropped 26 conversations / ~5.2k messages from the
  # 2026-07-09 export. The single-file JSON is keyed by unique JID so it cannot
  # collide, and is a verified strict superset of the per-chat output. ingest.py
  # globs result/*.json and iterates doc.items(), so one-file-many-JIDs ingests
  # with no code change.
  #
  # Purge stale per-chat files from old --per-chat runs first, or a leftover
  # clobbered "Daniel-Printz.json" (status-only) would sit in result/ next to the
  # good result.json and get re-ingested. Run the exporter FROM the output dir so
  # media lands under "$WA_OUTPUT" (it writes media relative to the CWD).
  mkdir -p "$WA_OUTPUT/result"
  find "$WA_OUTPUT/result" -maxdepth 1 -name '*.json' -delete 2>/dev/null || true
  ( cd "$WA_OUTPUT" && uvx whatsapp-chat-exporter \
      --ios \
      --backup "$BACKUP_DIR/$UDID" \
      --output "$WA_OUTPUT" \
      --json "$WA_OUTPUT/result/result.json" --avoid-encoding-json \
      --no-html ) >>"$LOG" 2>&1 \
    || fail "whatsapp-chat-exporter failed"
  log "extraction complete (single JSON: $WA_OUTPUT/result/result.json)"
fi

# --- deterministic analysis (free, no API) ----------------------------------
# Ingest the fresh export and rebuild scope + threads so the app shows current
# data. Idempotent and cost-free (paid embed/cluster stay manual). A failure
# here must NOT fail the run: The export is safe on Drive and re-ingested next
# time, so it is soft-guarded.
# STATS ends up in the final notification: How many messages were added and the
# date range, so the "done" banner is actually informative. ANALYZE_NOTE flags a
# soft analysis failure in the title (the backup itself still succeeded).
STATS=""; ANALYZE_NOTE=""
DB="$(cd "$(dirname "$0")" && pwd)/unthread.db"
q() { sqlite3 "$DB" "$1" 2>/dev/null; }   # quiet; empty on any error
if [ "$EXTRACT" = 1 ] && [ "$ANALYZE" = 1 ]; then
  before_count="$(q 'SELECT COUNT(*) FROM messages')"; before_count="${before_count:-0}"
  before_max="$(q 'SELECT COALESCE(MAX(ts),0) FROM messages')"; before_max="${before_max:-0}"
  log "running deterministic analysis (ingest → scope → thread)"
  if "$(dirname "$0")/analyze.sh" --source "$WA_OUTPUT/result" >>"$LOG" 2>&1; then
    log "analysis complete"
    after_count="$(q 'SELECT COUNT(*) FROM messages')"; after_count="${after_count:-$before_count}"
    after_max="$(q 'SELECT COALESCE(MAX(ts),0) FROM messages')"; after_max="${after_max:-$before_max}"
    new_msgs=$(( after_count - before_count ))
    latest="$(date -r "$after_max" '+%b %-d, %H:%M' 2>/dev/null || echo '?')"
    if [ "$new_msgs" -gt 0 ] && [ "$before_max" -gt 0 ]; then
      from="$(date -r "$before_max" '+%b %-d' 2>/dev/null || echo '?')"
      STATS="+$new_msgs messages ($from → $latest)"
    elif [ "$new_msgs" -gt 0 ]; then
      STATS="+$new_msgs messages (through $latest)"
    else
      STATS="No new messages (current through $latest)"
    fi
    log "stats: $STATS"
  else
    log "WARN: analysis failed (export is safe; will retry next run)"
    ANALYZE_NOTE=": Analysis failed, retries next run"
  fi
fi

log "all done${STATS:+ ($STATS)}"
notify "WhatsApp backup done${ANALYZE_NOTE}" \
  "${STATS:-Backup + extraction finished ($TODAY)}"

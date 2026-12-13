#!/usr/bin/env bash
# Privileged maintenance helper for the unthread app.
#
# Installed by provision.sh (and refreshed by install-units.sh) to a
# ROOT-OWNED path (/usr/local/sbin/unthread-maint) and exposed to a single
# non-root admin via a NOPASSWD sudoers rule (deploy/sudoers.d/unthread-maint)
# so routine ops don't need full root or an interactive `su`.
#
#     sudo unthread-maint status
#     sudo unthread-maint restart
#     sudo unthread-maint logs 100
#     sudo unthread-maint backup
#     sudo unthread-maint analyze      # deterministic pipeline (+ paid summarize)
#     sudo unthread-maint refine       # PAID Gemini pipeline (embeddings+labels)
#     echo 'SELECT ...' | sudo unthread-maint sql   # READ-ONLY query (stdin)
#     sudo unthread-maint thread 8147  # dump one thread's raw message rows
#     sudo unthread-maint feedback     # my open notes about the app, oldest first
#     sudo unthread-maint push-reset   # forget every push subscription
#
# SECURITY MODEL: A mostly fixed-action allowlist. The mutating verbs
# (restart/backup/analyze/refine/push-reset) take NO caller arguments, with one
# exception:
# `feedback-done <id>` / `feedback-open <id>` set one app_feedback row's done_at,
# so they take a NUMERIC id (validated to digits by _id, then interpolated into a
# canned UPDATE that names that one table and one column). They can close or
# reopen a note I typed and nothing else, and each undoes the other. The other
# exception is the READ-ONLY pair `sql`/`thread`: `sql` runs caller-supplied SQL
# (read from stdin, so nothing lands on the command line), but ALWAYS against the
# DB opened read-only: `-readonly` plus `?mode=ro`, as the unprivileged user,
# with ATTACH rejected. So it can read THIS app's data but cannot write the DB,
# open other files, or escalate. That grants no more than the deploy rule already
# does (arbitrary code as the service user), so it's an acceptable widening for a
# single-admin box. Anything that pulls new code or edits .env is still
# deliberately NOT here (root-equivalent: Stays behind real root). The script
# must live at a path the unthread service user cannot write (hence
# /usr/local/sbin, root:root), else it could rewrite it and escalate via the
# sudoers rule.
#
# `analyze` and `refine` run project pipeline scripts as the unthread user
# under a shared flock, so they can't race the ingestion "commit". Neither
# takes any argument, so the allowlist property holds.

set -euo pipefail

SVC="unthread.service"
BRIDGE_SVC="unthread-bridge.service"

UNTHREAD_USER="${UNTHREAD_USER:-unthread}"
UNTHREAD_CODE_DIR="${UNTHREAD_CODE_DIR:-/opt/unthread}"
UNTHREAD_DATA_DIR="${UNTHREAD_DATA_DIR:-/var/lib/unthread}"
UNTHREAD_DB="${UNTHREAD_DATA_DIR}/unthread.db"
# whatsmeow's own store (linked-device session + the chat settings it syncs
# down from app state). Service-user-owned, 0700: Unreadable to the admin.
BRIDGE_DB="${UNTHREAD_DATA_DIR}/bridge/unthread-bridge-session.db"
LOCKFILE="${UNTHREAD_DATA_DIR}/pipeline.lock"

# Env every pipeline run needs: DB + media paths + a writable log + uv cache,
# all under the data dir (the code dir defaults in config.py point at the Mac).
_pipeline_env=(
    UNTHREAD_DB="${UNTHREAD_DB}"
    UNTHREAD_MEDIA_ROOT="${UNTHREAD_DATA_DIR}/media-source"
    UNTHREAD_MEDIA_CACHE="${UNTHREAD_DATA_DIR}/media"
    # Uploaded WhatsApp DBs (ChatStorage.sqlite + ContactsV2.sqlite) for name
    # resolution: analyze.sh passes this to contacts.py --wa-dir.
    UNTHREAD_WA_DIR="${UNTHREAD_DATA_DIR}/media-source/wa-dbs"
    UNTHREAD_LOG="${UNTHREAD_DATA_DIR}/pipeline.log"
    UV_CACHE_DIR="${UNTHREAD_DATA_DIR}/.uv-cache"
)

usage() {
    cat <<EOF
Usage: unthread-maint <command>

  status         Backend service state
  restart        Restart the backend (unthread.service)
  logs [N] [SINCE [UNTIL]]
                 Last N backend log lines (default 50). SINCE and UNTIL limit the
                 window, in server time: YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS]
  bridge-logs [N] [SINCE [UNTIL]]
                 Last N bridge log lines (default 50). The bridge journals under
                 the service user, so an admin can't read it directly, and its
                 failures (app-state divergence, send/read errors) are otherwise
                 invisible from outside the box.
  backup         Snapshot unthread.db (VACUUM INTO timestamped .bak in the
                 data dir), plus the Web Push key beside it: Take one before
                 any bulk seed/ingest.
  analyze        Run the deterministic pipeline (analyze.sh: migrate → ingest →
                 contacts → scope → thread → summarize → cache_media → prune).
                 Idempotent. Free EXCEPT summarize, which calls Gemini
                 Flash-Lite (content-hash cached, so only new/changed threads
                 spend: Cents at most). Held under the pipeline flock.
  transcribe     PAID: Transcribe the voice messages that have none, and
                 summarize the long ones (transcribe_voice.py). Reaches back
                 TRANSCRIBE_MAX_AGE_DAYS (30) only, so it costs about a cent a
                 month and never buys the backlog. Cached by the AUDIO's hash, so
                 a re-run is free and a phone backfill does not re-buy what it
                 supersedes.
  refine         Run the PAID pipeline (refine.sh: disentangle → embed → merge
                 → embed → summarize → cluster). Costs a few cents of Gemini
                 (cached/incremental). Held under the pipeline flock.
  refine-if-changed
                 Like refine, but a no-op unless an in-scope chat gained messages
                 since the last refine (refine.sh --if-changed). What the nightly
                 unthread-refine.timer runs, so quiet days cost nothing.
  interests      PAID interest pass (interests.sh): expand terms → retrieve from
                 FTS → judge the survivors. Verdicts cache, rejects included, so
                 a re-run over unchanged messages is free.
  interests-seed Insert the sample interests. Idempotent.
  interests-dry  Candidate counts only, judges nothing. Run this on anything
                 newly added or re-worded: the count is what the guard trips on.
  interests-reexpand
                 interests-dry with the cached terms dropped first, for after an
                 expansion-PROMPT change (a prose edit re-expands on its own).
  interests-terms
                 READ-ONLY per-term retrieval quality, scored off verdicts
                 already cached, free, no model call. Per term: how many
                 messages it retrieved, how many the judge kept, and \`only\`, the
                 accepts no other term catches. A term with a low rate AND a low
                 \`only\` is dead weight; a low rate alone may just be overlap.
  interests-score
                 READ-ONLY precision/recall of the JUDGE against the reader's own
                 "not relevant" labels: Free. The only non-anecdotal measure of
                 whether a prompt/term/context change helped. Empty until the UI
                 has collected labels.
  interests-list  READ-ONLY, free: one line per interest with its total accepted
                 hits and how many of those the last 7 days judged. Answers "the
                 nightly ran, what did it find, and for which interest", which
                 the \`runs\` totals give only in aggregate.
  interests-recheck
                 PAID but small (~\$0.03): re-judge 50 sampled verdicts per
                 interest and print where the current judge disagrees with the
                 cached one. Writes nothing. The stand-in for interests-score
                 while there are no labels: It says which verdict CHANGED, not
                 which was right, so read the flipped messages it prints.
  eval-disentangle
                 PAID (~\$0.30), writes nothing: run several disentanglement
                 models over one sample of our own busy days and print how they
                 differ. The number to read is \`slope\`: how many more groups a
                 model finds as a day gets bigger. Our production cut is nearly
                 flat, which a 200-message day does not deserve. Metrics only:
                 an LLM judge is a second, dearer pass, worth buying only if
                 these numbers leave two candidates tied.
  eval-checks [models]   (needs the private eval_pins.py in the code dir)
                 PAID but tiny (~\$0.02 a model), writes nothing: run the
                 hand-judged regression checks for the disentangle PROMPT. Each
                 check is a grouping I read a day and decided by hand, so this
                 answers "did my prompt edit break something we already knew",
                 which eval-disentangle never asks. Free to re-run: One call per
                 day, cached on model+prompt. A CSV of models scores them all on
                 the same days, which IS ground truth, unlike eval-disentangle.
                   unthread-maint eval-checks gpt-5.6-luna,gemini-3.8-flash
  interests-rejudge
                 PAID and expensive (~\$0.25): throw away every cached verdict and
                 judge the whole candidate set again. Needed after a change to
                 the JUDGE, which (unlike a prose edit) invalidates nothing on
                 its own. Snapshots the DB first. The reader's labels survive.
  sql            Run a READ-ONLY SQL query (read from stdin) against unthread.db
                 and print the result as a -box table. Opened read-only as the
                 unthread user; ATTACH is rejected. For debugging data only.
                   echo 'SELECT count(*) FROM messages' | unthread-maint sql
  thread <id>    Dump one thread's raw message rows (chronological): id, sender,
                 time, type/meta/media flags, and an 80-char body preview.
  actions [N]    Last N user actions (default 50) from the action_log audit trail:
                 archive/snooze/save/send/react, newest first. The triage tables
                 are last-write-wins, so this is the only record of WHEN you hid
                 something: Start here for "why did this come back?".
  push-log [N]   READ-ONLY: last N notification decisions (default 40), newest
                 first, from BOTH ends: The server's fan-out and what each device
                 did with it. The first stop for "why did this notification
                 appear?", which the server alone can never answer: Every rule
                 about drawing, redrawing and suppressing runs in the browser's
                 service worker. One record per row (-line), `detail` is JSON.
  runs [N]       READ-ONLY per-step report of the last N pipeline runs (default
                 5), newest first: seconds, and what each step did to the thread /
                 message / mark counts and to the paid LLM+embedding totals. The
                 pipeline re-cuts every thread on every run, so counts move by
                 design: This says by how much, and which step moved them.
  feedback       READ-ONLY: the OPEN app-feedback notes, oldest first, my own
                 ideas and gripes, typed into the app's hamburger menu, each with
                 the screen it was written on. One record per note (-line, not a
                 table): the note is prose and a box column mangles it.
  feedback-all   READ-ONLY: the same pile with the closed notes back in, each
                 with the day it was closed. What a "feedback #N" in a code
                 comment points at.
  feedback-done <id>
                 Close one note, once it is implemented or rejected. Marks it
                 done, never deletes: A deleted id gets handed to the next note.
  feedback-open <id>
                 Reopen a closed note. The undo for feedback-done. These two are
                 the only mutating verbs that take an argument, and they can
                 reach nothing but that row's done_at.
  doctor         READ-ONLY consistency check (doctor.py): ghost threads,
                 unclassified messages, unlabelled sources. Exits nonzero on a
                 violation. Worth running after analyze/refine.
  push-reset     Delete every push subscription and print how many went.
                 Browsers with notifications on re-subscribe on their next app
                 open. Use after a domain move, which strands the old origin's
                 subscriptions.
EOF
}

# Validate an optional line-count arg: 1-4 digits, nothing else.
_lines() {
    local n="${1:-50}"
    if ! printf '%s' "${n}" | grep -qE '^[0-9]{1,4}$'; then
        echo "unthread-maint: line count must be 1-4 digits, got '${n}'" >&2
        exit 2
    fi
    printf '%s' "${n}"
}

# Validate an optional log window bound and print it as journalctl wants it.
# A "T" joins date and time, so the value survives the ssh command line.
_when() {
    if ! printf '%s' "${1}" | grep -qE '^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}(:[0-9]{2})?)?$'; then
        echo "unthread-maint: time must be YYYY-MM-DD[THH:MM[:SS]], got '${1}'" >&2
        exit 2
    fi
    printf '%s' "${1/T/ }"
}

# journalctl for unit $1: The last $2 lines, within an optional SINCE $3 and
# UNTIL $4. Each value is checked before it reaches journalctl.
_journal() {
    local n since until
    n="$(_lines "${2:-}")" || exit 2
    local args=(--no-pager -u "$1" -n "${n}")
    if [ -n "${3:-}" ]; then since="$(_when "$3")" || exit 2; args+=(--since "${since}"); fi
    if [ -n "${4:-}" ]; then until="$(_when "$4")" || exit 2; args+=(--until "${until}"); fi
    journalctl "${args[@]}"
}

# Validate a numeric id (thread/msg): Digits only. Prevents any SQL/shell
# metacharacter from reaching the canned queries below.
_id() {
    local n="${1:-}"
    if ! printf '%s' "${n}" | grep -qE '^[0-9]{1,15}$'; then
        echo "unthread-maint: expected a numeric id, got '${n}'" >&2
        exit 2
    fi
    printf '%s' "${n}"
}

# Validate a CSV of model names. Same reason as _id: The value IS interpolated
# into a `sh -c` string, so only these characters may reach it. Every provider's
# ids are drawn from this set (gpt-5.6-luna, gemini-2.5-flash-lite,
# claude-haiku-4-5-20251001), so the set costs us no model.
_models() {
    local m="${1:-}"
    if ! printf '%s' "${m}" | grep -qE '^[A-Za-z0-9][A-Za-z0-9._,-]{0,200}$'; then
        echo "unthread-maint: expected model names, got '${m}'" >&2
        exit 2
    fi
    printf '%s' "${m}"
}

# Run read-only SQL against the DB as the unthread user. The query is passed as
# a single argv element to sqlite3 (no shell re-parse) and the DB is opened
# read-only two ways (`-readonly` + `?mode=ro`), so it can't write. -box renders
# a bordered table that's easy to read back. $2 overrides it for output that is
# prose rather than columns (see `feedback`).
_sql_ro() {
    exec sudo -u "${UNTHREAD_USER}" sqlite3 -readonly "${2:--box}" \
        "file:${UNTHREAD_DB}?mode=ro" "$1"
}

# Run a repo pipeline script as the unthread user, under the shared flock so
# it can't overlap the ingestion commit. Fixed script path, fixed --db, no
# argument passthrough.
# Forward paid-API secrets from the data-dir .env: The single secret store, also
# read by systemd's EnvironmentFile for the backend. config.py's load_dotenv only
# reads the CODE dir (/opt/unthread/.env, empty here) and `sudo -u` scrubs the
# ambient env, so without this a PAID pass can't see GEMINI_API_KEY and aborts
# with "no API key". We run as root here, so we can read the 0640 data-dir .env
# the service user's env cannot. Fixed key names only: No arbitrary passthrough.
#
# A function rather than a block inside _run_pipeline, because that is exactly how
# it went missing: Interests-recheck is paid but calls interests.py directly (it
# must open the DB read-only, which the pipeline wrapper does not do), so it was
# written from the shape of the FREE read-only verbs beside it and inherited an
# env with no key. Every paid path builds its env through here now.
_paid_env() {
    local pairs=("${_pipeline_env[@]}") env_file="${UNTHREAD_DATA_DIR}/.env" k v
    if [ -r "${env_file}" ]; then
        # THREAD_TZ is no secret, but the day cut needs the backend's value.
        for k in GEMINI_API_KEY GOOGLE_API_KEY OPENAI_API_KEY \
                 ANTHROPIC_API_KEY ANTHROPIC_WORKSPACE_ID THREAD_TZ; do
            v="$(grep -E "^${k}=" "${env_file}" | tail -n1 | cut -d= -f2- || true)"
            v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"   # strip quotes
            [ -n "${v}" ] && pairs+=("${k}=${v}")
        done
    fi
    printf '%s\n' "${pairs[@]}"
}

_run_pipeline() {
    local script="$1"; shift
    # Any remaining args are FIXED literals chosen by this script's own case
    # branches (e.g. --if-changed), never caller input, so the no-passthrough
    # allowlist property still holds.
    local extra=("$@")
    if [ ! -x "${UNTHREAD_CODE_DIR}/${script}" ]; then
        echo "unthread-maint: ${UNTHREAD_CODE_DIR}/${script} not found or not executable" >&2
        exit 1
    fi

    local env_pairs=() line
    while IFS= read -r line; do env_pairs+=("${line}"); done < <(_paid_env)

    echo "=== unthread-maint ${script%.sh} ${extra[*]+${extra[*]}}, as ${UNTHREAD_USER} (flock ${LOCKFILE}) ==="
    flock "${LOCKFILE}" \
        sudo -u "${UNTHREAD_USER}" env "${env_pairs[@]}" \
        bash "${UNTHREAD_CODE_DIR}/${script}" --db "${UNTHREAD_DB}" ${extra[@]+"${extra[@]}"}
    # No backend restart after: The server reads the new commits and tells
    # open tabs itself (server.py _watch_external_commits). A restart cost ~6s
    # of 503 per run.
}

case "${1:-}" in
    status)
        systemctl --no-pager --lines=0 status "${SVC}" || true
        ;;
    restart)
        systemctl restart "${SVC}"
        systemctl --no-pager --lines=0 status "${SVC}"
        ;;
    logs)
        _journal "${SVC}" "${2:-}" "${3:-}" "${4:-}"
        ;;
    bridge-logs)
        _journal "${BRIDGE_SVC}" "${2:-}" "${3:-}" "${4:-}"
        ;;
    bridge-settings)
        # Canned read-only dump of what WhatsApp itself says about each chat:
        # mute, pin, archive. whatsmeow keeps these in its own session DB, filled
        # from the `regular_low` app-state collection with no bridge code of ours
        # involved (appstate.go dispatches IndexMute -> PutMutedUntil).
        #
        # CANNED, not an arbitrary-SQL twin of `sql`. That DB also holds the
        # linked-device signing keys, and a free-form query against it would turn
        # this NOPASSWD helper into a key dump. The allowlist property is the whole
        # point of the helper tier, so the query is fixed here.
        #
        # muted_until is unix SECONDS, with two magic values whatsmeow writes:
        # 0 = not muted, -1 = muted forever (its store.MutedForever).
        if [ ! -f "${BRIDGE_DB}" ]; then
            echo "unthread-maint bridge-settings: no bridge session DB at ${BRIDGE_DB}" >&2
            echo "  (the bridge is not linked yet: See install-units.sh)" >&2
            exit 1
        fi
        exec sudo -u "${UNTHREAD_USER}" sqlite3 -readonly -box \
            "file:${BRIDGE_DB}?mode=ro" \
            "SELECT chat_jid,
                    CASE muted_until
                        WHEN  0 THEN 'no'
                        WHEN -1 THEN 'forever'
                        ELSE datetime(muted_until,'unixepoch')
                    END AS muted,
                    pinned, archived
             FROM whatsmeow_chat_settings
             WHERE muted_until <> 0 OR pinned <> 0 OR archived <> 0
             ORDER BY muted_until, chat_jid"
        ;;
    backup)
        # Consistent snapshot of unthread.db as the unthread user. VACUUM
        # INTO is atomic on a live WAL-mode DB (unlike cp, which can tear).
        # Fixed timestamped path under the data dir. No arg passthrough.
        if [ ! -f "${UNTHREAD_DB}" ]; then
            echo "unthread-maint backup: no DB at ${UNTHREAD_DB}" >&2
            exit 1
        fi
        dest="${UNTHREAD_DATA_DIR}/unthread.db.bak.$(date +%Y%m%d-%H%M%S)"
        sudo -u "${UNTHREAD_USER}" sqlite3 "${UNTHREAD_DB}" "VACUUM INTO '${dest}'"
        sudo -u "${UNTHREAD_USER}" sqlite3 "${dest}" "PRAGMA integrity_check" | head -1
        ls -la "${dest}"
        echo "backup written: ${dest}"
        # The Web Push signing key is not in the DB and cannot be regenerated:
        # a fresh one leaves every subscribed browser silently unable to receive
        # anything (push.py). One copy, since the key never changes.
        if [ -f "${UNTHREAD_DATA_DIR}/vapid.json" ]; then
            sudo -u "${UNTHREAD_USER}" cp "${UNTHREAD_DATA_DIR}/vapid.json" "${dest}.vapid.json"
            echo "vapid key written: ${dest}.vapid.json"
        fi
        ;;
    analyze)
        _run_pipeline analyze.sh
        ;;
    refine)
        echo "NOTE: refine runs PAID Gemini calls (embeddings + summaries/labels)."
        echo "      Cost is a few cents/run (incremental + cached in llm_artifacts)."
        _run_pipeline refine.sh
        ;;
    refine-if-changed)
        # Change-gated PAID refine: The nightly timer's entrypoint. refine.sh exits
        # 0 before any work when no in-scope chat gained messages since last refine.
        _run_pipeline refine.sh --if-changed
        ;;
    transcribe)
        # Paid, and writes voice_transcripts rows. Cheap and idempotent: The
        # audio hash keys the cache, so only messages we have never transcribed
        # cost anything. Under the pipeline flock like every other DB writer.
        echo "NOTE: transcribe runs PAID Gemini calls on voice-message audio."
        echo "      Last TRANSCRIBE_MAX_AGE_DAYS (30) only, ~a cent a month."
        echo "      Cached by audio hash, so a re-run costs nothing, EXCEPT"
        echo "      after a TRANSCRIBE_PROMPT_VER bump: That re-buys the window."
        _tr_env=()
        while IFS= read -r line; do _tr_env+=("${line}"); done < <(_paid_env)
        exec flock "${LOCKFILE}" \
            sudo -u "${UNTHREAD_USER}" env "${_tr_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run transcribe_voice.py --db '${UNTHREAD_DB}'"
        ;;
    interests-seed)
        # Insert the sample interests (seed_interests.py) and stop.
        # Idempotent: An existing label is left alone, prose and all.
        _run_pipeline interests.sh --seed-only
        ;;
    interests-dry)
        # Free apart from one expansion call per not-yet-expanded interest. Prints
        # each interest's candidate count, which is what the spend guard trips on
        # - run this before `interests` on anything newly added or re-worded.
        _run_pipeline interests.sh --dry-run
        ;;
    interests-reexpand)
        # Same as interests-dry, but throws the cached terms away first. For when
        # the expansion PROMPT changed: A prose edit re-expands on its own (the
        # cache is keyed by interest version), a prompt edit is invisible to it.
        _run_pipeline interests.sh --dry-run --re-expand
        ;;
    interests)
        echo "NOTE: interests runs PAID Gemini calls (term expansion + judging)."
        echo "      Only FTS survivors are judged and verdicts are cached, so a"
        echo "      re-run over unchanged messages is free. First backfill ~\$0.04."
        _run_pipeline interests.sh
        ;;
    interests-terms)
        # Read-only per-term retrieval quality, scored off verdicts already in
        # interest_hits: No model call, so free. Takes no caller argument, and
        # interests.py opens the DB ?mode=ro on this path. Needs the project venv
        # (it imports config), hence uv rather than plain sqlite3.
        exec sudo -u "${UNTHREAD_USER}" env "${_pipeline_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run interests.py --db '${UNTHREAD_DB}' --terms"
        ;;
    interests-score)
        # Read-only: How the judge scored against the reader's own labels. Free,
        # same shape and safety as interests-terms. Empty until the UI has
        # collected labels.
        exec sudo -u "${UNTHREAD_USER}" env "${_pipeline_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run interests.py --db '${UNTHREAD_DB}' --score"
        ;;
    interests-list)
        # Free and read-only, same shape and safety as interests-terms.
        exec sudo -u "${UNTHREAD_USER}" env "${_pipeline_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run interests.py --db '${UNTHREAD_DB}' --list"
        ;;
    interests-recheck)
        # Paid, but the DB is opened read-only on this path: A recheck compares
        # verdicts, it must not produce them. Saving them would overwrite the
        # very thing it is measuring against. Hence interests.py directly rather
        # than _run_pipeline, and hence _paid_env, since the surrounding verbs
        # this was modelled on are free and need no key.
        echo "NOTE: interests-recheck runs PAID Gemini calls (~\$0.03), and"
        echo "      writes nothing. Disagreement is not error: Read the flips."
        _recheck_env=()
        while IFS= read -r line; do _recheck_env+=("${line}"); done < <(_paid_env)
        exec sudo -u "${UNTHREAD_USER}" env "${_recheck_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run interests.py --db '${UNTHREAD_DB}' --recheck"
        ;;
    eval-disentangle)
        # Paid, read-only, writes nothing to the DB: It compares disentanglement
        # models on a sample of our own days, because no public benchmark
        # measures this task. Same shape as interests-recheck for the same
        # reason (a measurement must not become the thing measured), and the
        # model cuts are cached in a JSON file beside the data dir so a re-run
        # only pays for what changed.
        echo "NOTE: eval-disentangle runs PAID calls across several providers"
        echo "      (~\$1.80: 100 days x 6 models). Metrics only: judging is a"
        echo "      separate decision, made once these numbers are in. Writes"
        echo "      no DB rows, and the cuts are cached for the judge pass."
        _eval_env=()
        while IFS= read -r line; do _eval_env+=("${line}"); done < <(_paid_env)
        exec sudo -u "${UNTHREAD_USER}" env "${_eval_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run eval_disentangle.py --db '${UNTHREAD_DB}' --cache '${UNTHREAD_DATA_DIR}/eval-cache.json' --judge ''"
        ;;
    eval-checks)
        # Paid, read-only, writes nothing to the DB. The sample is real message
        # text pulled from the archive on first run, so it is written beside the
        # data dir rather than into the git checkout, and never committed.
        # An optional CSV of models scores each one on the same days. Cuts are
        # cached per model, so a candidate is paid for once: The price below is
        # per model NOT yet in the cache.
        _checks_models=""
        if [ -n "${2:-}" ]; then _checks_models="--models $(_models "$2")"; fi
        # Each run past the first is a fresh call per model and day, so the
        # price scales with it. One digit caps a typo at nine.
        _checks_runs="${3:-1}"
        if ! printf '%s' "${_checks_runs}" | grep -qE '^[1-9]$'; then
            echo "unthread-maint: expected runs 1-9, got '${_checks_runs}'" >&2
            exit 2
        fi
        # `prompts` as $4 reads draft prompts as JSON on stdin, so a draft is
        # scored without a deploy. Stdin, like `sql`: No path or text on the
        # command line.
        _checks_prompts=""
        case "${4:-}" in
            "") ;;
            prompts) _checks_prompts="--prompts -" ;;
            *) echo "unthread-maint: expected 'prompts' or nothing, got '$4'" >&2
               exit 2 ;;
        esac
        echo "NOTE: eval-checks runs PAID calls (~\$0.02 per model and run: 7 days)."
        echo "      It checks the PROMPT against hand-judged groupings. Pass a"
        echo "      CSV of models to compare them instead. Writes no DB rows,"
        echo "      and cuts are cached per model+prompt, so a re-run is free."
        _checks_env=()
        while IFS= read -r line; do _checks_env+=("${line}"); done < <(_paid_env)
        exec sudo -u "${UNTHREAD_USER}" env "${_checks_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run eval_checks.py --db '${UNTHREAD_DB}' --cache '${UNTHREAD_DATA_DIR}/eval-cache.json' --sample '${UNTHREAD_DATA_DIR}/eval-sample.jsonl' --runs ${_checks_runs} ${_checks_models} ${_checks_prompts}"
        ;;
    eval-prompts)
        # Paid, read-only, writes nothing to the DB: eval-disentangle for draft
        # prompts. The drafts arrive as JSON on stdin (like `sql`), run on the
        # configured model over $2 sampled days, and a judge compares each draft
        # with the shipped prompt on every day where the cuts differ. Days are
        # capped: The judge is the dear half and scales with them.
        _ep_days="${2:-100}"
        if ! printf '%s' "${_ep_days}" | grep -qE '^[1-9][0-9]?$|^[12][0-9][0-9]$'; then
            echo "unthread-maint: expected days 1-299, got '${_ep_days}'" >&2
            exit 2
        fi
        echo "NOTE: eval-prompts runs PAID calls: ~\$0.0012 per day and draft to"
        echo "      cut, ~\$0.03 per differing day and draft to judge (Opus)."
        echo "      Writes no DB rows. Cuts are cached, the judge is not."
        _ep_env=()
        while IFS= read -r line; do _ep_env+=("${line}"); done < <(_paid_env)
        exec sudo -u "${UNTHREAD_USER}" env "${_ep_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run eval_disentangle.py --db '${UNTHREAD_DB}' --cache '${UNTHREAD_DATA_DIR}/eval-cache.json' --prompts - --days ${_ep_days} --judge-days ${_ep_days}"
        ;;
    interests-rename)
        # FREE, and it calls nothing: It only NULLs `interests.label`, and the
        # web app derives the replacement on the next read of the list. No
        # version bump, so no verdict is invalidated. For after the naming
        # prompt changes: `_name_unnamed` only covers a name that is MISSING.
        echo "NOTE: interests-rename forgets the stored titles. The app derives"
        echo "      fresh ones on the next read of the Interests list. Free, and"
        echo "      no verdicts are touched."
        exec sudo -u "${UNTHREAD_USER}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run interests.py --db '${UNTHREAD_DB}' --rename"
        ;;
    interests-rejudge)
        # Through interests.sh, not interests.py, for the snapshot: This DELETEs
        # cached verdicts before re-judging, and that is the one interests
        # operation that destroys work already paid for.
        echo "NOTE: interests-rejudge DISCARDS cached verdicts and judges the set"
        echo "      again: PAID, ~\$0.25 for a full pass. Only needed after the"
        echo "      JUDGE changed; a prose edit re-judges on its own."
        echo "      Works one interest at a time, on its own hour-long budget"
        echo "      (not the nightly 900s), so a full corpus finishes in one go"
        echo "      at ~22 min. Interests it did not reach keep their verdicts."
        _run_pipeline interests.sh --re-judge
        ;;
    sql)
        # READ-ONLY ad-hoc query. Read the SQL from stdin (never the command line,
        # so no quoting/injection surface and no arg-length limit). The DB is
        # opened read-only, so writes are impossible. We additionally reject ATTACH
        # so a query can't reach files other than this app's DB.
        if [ ! -f "${UNTHREAD_DB}" ]; then
            echo "unthread-maint sql: no DB at ${UNTHREAD_DB}" >&2
            exit 1
        fi
        q="$(cat)"
        if [ -z "${q//[[:space:]]/}" ]; then
            echo "unthread-maint sql: no query on stdin" >&2
            exit 2
        fi
        if printf '%s' "${q}" | grep -qiE '\battach\b'; then
            echo "unthread-maint sql: ATTACH is not allowed" >&2
            exit 2
        fi
        _sql_ro "${q}"
        ;;
    thread)
        # Canned read-only dump of one thread's raw rows: The most common
        # debugging view. Numeric id only (validated), so nothing but digits
        # reaches the query string.
        id="$(_id "${2:-}")"
        _sql_ro "SELECT msg_id, from_me, sender,
                        datetime(ts,'unixepoch') AS ts,
                        message_type AS mtype, is_meta, is_media, mime,
                        substr(COALESCE(NULLIF(TRIM(text),''),
                                        NULLIF(TRIM(caption),''),''),1,80) AS body
                 FROM messages WHERE thread_id=${id}
                 ORDER BY ts, msg_id"
        ;;
    actions)
        # Canned read-only tail of the user-action audit trail (server.py's
        # log_actions middleware). The first stop for "did I archive this, and
        # when?": The triage tables are last-write-wins, so they can't answer it.
        # Numeric limit only (validated), so nothing but digits reaches the query.
        n="$(_id "${2:-50}")"
        _sql_ro "SELECT id, datetime(ts,'unixepoch','localtime') AS at,
                        method, path, status, ms, detail
                 FROM action_log ORDER BY ts DESC, id DESC LIMIT ${n}"
        ;;
    push-log)
        # Both halves of every notification decision (db/schema.sql push_log):
        # What the server sent, and what each device then held, closed and drew.
        # The rows pair up, server row then worker row, which is the whole point:
        # A 'worker' row with no 'server' row before it is a device announcing
        # something nobody sent. -line rather than -box because `detail` is JSON
        # and a box column stretches to the longest one. Numeric limit only.
        n="$(_id "${2:-40}")"
        _sql_ro "SELECT id, datetime(ts,'unixepoch','localtime') AS at,
                        side, kind, device, detail
                 FROM push_log ORDER BY ts DESC, id DESC LIMIT ${n}" -line
        ;;
    runs)
        # Per-step pipeline history. Same shape as doctor: Needs the project venv
        # (it imports config), and pipeline_log.py --report opens the DB
        # read-only, so this can't write. Numeric count only (validated).
        n="$(_id "${2:-5}")"
        exec sudo -u "${UNTHREAD_USER}" env "${_pipeline_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run pipeline_log.py --db '${UNTHREAD_DB}' --report ${n}"
        ;;
    feedback)
        # The app-feedback pile (db/schema.sql app_feedback): What I asked the
        # app to do differently, and from which screen. Open notes only, oldest
        # first, so it reads as a queue. -line rather than -box because a note is
        # a sentence, and a box column stretches to the longest one.
        _sql_ro "SELECT id,
                        datetime(ts,'unixepoch','localtime') AS at,
                        view, url, note
                 FROM app_feedback WHERE done_at IS NULL ORDER BY id" -line
        ;;
    feedback-all)
        # The same pile with the closed notes back in, each carrying the day it
        # was closed. This is the archive a code comment citing "feedback #N"
        # points into, so it must stay readable long after the work landed.
        _sql_ro "SELECT id,
                        datetime(ts,'unixepoch','localtime') AS at,
                        datetime(done_at,'unixepoch','localtime') AS done,
                        view, url, note
                 FROM app_feedback ORDER BY id" -line
        ;;
    feedback-done|feedback-open)
        # Close a note once it is built or rejected, or reopen one. With
        # push-reset, the only verbs here that open the DB writable, so they are
        # deliberately as narrow as they can be: One canned UPDATE each, one
        # table, one column, one validated numeric id. They never delete,
        # because a freed id gets handed to the next note (see db/schema.sql),
        # and because a verb that only moves a timestamp is one the other verb
        # can undo.
        #
        # COALESCE so closing a note twice keeps the FIRST date. changes() then
        # means one thing only: 0 = no note with that id.
        id="$(_id "${2:-}")"
        if [ "$1" = "feedback-done" ]; then
            set_to="COALESCE(done_at, strftime('%s','now'))"
            did="done"
        else
            set_to="NULL"
            did="reopened"
        fi
        n="$(sudo -u "${UNTHREAD_USER}" sqlite3 "${UNTHREAD_DB}" \
            "UPDATE app_feedback SET done_at=${set_to} WHERE id=${id};
             SELECT changes()")"
        if [ "${n}" = "0" ]; then
            echo "unthread-maint $1: no feedback with id ${id}" >&2
            exit 1
        fi
        echo "feedback ${id} ${did}"
        ;;
    push-reset)
        # One canned DELETE, no argument. Safe to wipe: The app re-subscribes
        # on every load while notifications are on, and subscribe upserts.
        n="$(sudo -u "${UNTHREAD_USER}" sqlite3 "${UNTHREAD_DB}" \
            "DELETE FROM push_subscriptions; SELECT changes()")"
        echo "push subscriptions deleted: ${n}"
        ;;
    doctor)
        # Read-only invariant check. Takes no caller argument, and doctor.py
        # opens the DB with ?mode=ro, so this can't write, but it needs the
        # project venv (it imports server.py for the shared SQL predicates),
        # hence uv rather than plain sqlite3.
        exec sudo -u "${UNTHREAD_USER}" env "${_pipeline_env[@]}" \
            sh -c "cd '${UNTHREAD_CODE_DIR}' && uv run doctor.py --db '${UNTHREAD_DB}' -v"
        ;;
    -h|--help|help|"")
        usage
        ;;
    *)
        echo "unthread-maint: unknown command '${1}'" >&2
        usage
        exit 1
        ;;
esac

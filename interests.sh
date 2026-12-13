#!/usr/bin/env bash
#
# interests.sh: PAID interest pass. Expands each subscribed interest's terms,
# retrieves candidates from FTS, and judges them against the interest's prose.
#
# Cheap by design: Recall is free (FTS), and only the survivors reach the model.
# Verdicts cache per (interest, message, interest version) with rejects included,
# so a re-run over unchanged messages costs nothing. A first full backfill of the
# seeded set costs cents.
#
# The spend guard lives in interests.py: An interest whose recall exceeds
# INTEREST_MAX_CANDIDATES refuses to judge and reports the count instead, so a
# sloppy expansion term is a log line rather than a bill. Run --dry-run first on
# a new interest to see that count.
#
# Usage:
#   ./interests.sh [--db PATH] [--seed-only] [--dry-run] [--re-expand] [--re-judge]
#     --db PATH     operate on this DB instead of the repo default
#     --seed-only   insert the sample interests, judge nothing
#     --dry-run     expand and count candidates, judge nothing (free apart from
#                   one expansion call per not-yet-expanded interest)
#     --re-expand   discard cached terms first, for when the expansion prompt
#                   changed (a prose edit re-expands on its own, via version)
#     --re-judge    discard cached VERDICTS first, for when the judge changed.
#                   This is the expensive one: Every candidate is judged again,
#                   ~$0.25 over the current set. The reader's labels survive.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

DB=""; SEED_ONLY=0; DRY=""; REEXPAND=""; REJUDGE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --db)        DB="${2:-}"; shift 2;;
        --seed-only) SEED_ONLY=1; shift;;
        --dry-run)   DRY="--dry-run"; shift;;
        --re-expand) REEXPAND="--re-expand"; shift;;
        --re-judge)  REJUDGE="--re-judge"; shift;;
        *) echo "interests.sh: unknown arg $1" >&2; exit 2;;
    esac
done
DB_ARG=(); [ -n "$DB" ] && DB_ARG=(--db "$DB")

# Snapshot first: This writes to the DB (new rows in interests/interest_terms/
# interest_hits), and the archive is expensive to rebuild. Same guard as refine.
"$HERE/backup_db.sh" ${DB:+"$DB"} || true

# Seeding is a one-shot bootstrap, NOT part of the pass. The hourly timer runs
# this script, so seeding from the run path re-inserted every worked example the
# reader had deleted in the app, within the hour, subscribed and re-judged. There
# is no tombstone to consult and there should not be one: Deleting an interest is
# already the whole gesture. `ut interests-seed` is how you ask for them.
if [ "$SEED_ONLY" = "1" ]; then
    uv run seed_interests.py "${DB_ARG[@]}"
    exit 0
fi

# Record what the pass judged, same as analyze/refine. The interest_hits diff is
# the paid work (rejects included). Best-effort: Never abort the run.
RUN_ID="$(date +%s)"
mark() { uv run pipeline_log.py "${DB_ARG[@]}" --pipeline interests --run-id "$RUN_ID" --step "$1" || true; }

mark start
uv run interests.py "${DB_ARG[@]}" --run $DRY $REEXPAND $REJUDGE
mark judge

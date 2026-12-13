#!/usr/bin/env bash
# Moved: The deploy lives in `bin/ut` now. This is a compatibility shim.
#
#     ./bin/ut deploy                 # default: UNTHREAD_HOST
#     ./bin/ut deploy user@host       # override target
#     ./bin/ut deploy --no-push       # skip the origin push
#
# It used to be a second, near-identical copy of the same steps, minus `ut
# deploy`'s health check and structural-change warning, so the two could drift
# and the weaker one won by muscle memory. One implementation now. This forwards.

set -euo pipefail

echo "note: deploy/deploy.sh is a shim, use \`./bin/ut deploy\` directly." >&2
exec "$(cd "$(dirname "$0")/.." && pwd)/bin/ut" deploy "$@"

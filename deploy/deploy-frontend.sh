#!/usr/bin/env bash
# Build the React SPA locally and rsync the static bundle to the VPS.
# Runs on the Mac (Node stays off prod).
#
# Apache serves /var/www/unthread and reverse-proxies /api + /auth to the
# FastAPI backend (see deploy/apache/unthread.conf).
#
# For a routine change prefer the one-command `./bin/ut deploy` (frontend +
# backend together). Use this script only when ONLY the frontend changed, or
# for the very first frontend push (it creates the web root if missing).
#
# Usage (runnable from anywhere: The script self-locates the repo root):
#     bash deploy/deploy-frontend.sh you@vps.example.com
#
# Override SSH options / target dir:
#     SSH_OPTS='-p 2222' bash deploy/deploy-frontend.sh you@host
#     WEB_ROOT=/var/www/unthread bash deploy/deploy-frontend.sh you@host

set -euo pipefail

VPS="${1:-}"
if [ -z "${VPS}" ]; then
    echo "Usage: $0 <ssh-target>   e.g.  $0 you@vps.example.com" >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WEB_DIR="${REPO_ROOT}/web"
WEB_ROOT="${WEB_ROOT:-/var/www/unthread}"
SSH_OPTS="${SSH_OPTS:-}"

if [ ! -d "${WEB_DIR}" ]; then
    echo "Error: ${WEB_DIR} not found." >&2
    exit 1
fi

echo "=== Building frontend (${WEB_DIR}) ==="
cd "${WEB_DIR}"
npm ci
npm run build

COMMIT="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "built from commit ${COMMIT}"

echo "=== Ensuring ${WEB_ROOT} exists on ${VPS} ==="
# Prefer a group-writable web root (no sudo). Only fall back to sudo if it's
# genuinely not writable: Avoids a spurious sudo prompt on every run.
if ssh ${SSH_OPTS} "${VPS}" "test -w ${WEB_ROOT}"; then
    echo "${WEB_ROOT} is writable: No sudo needed"
else
    # The deploy admin here has NOPASSWD sudo only for the fixed helper scripts,
    # not arbitrary commands, so we can't create/chown the web root ourselves.
    # provision.sh creates it (owned by MAINT_USER) on a fresh box. On an older
    # box, create it once as root, then re-run this. Fail with that instruction
    # rather than emitting a confusing "sudo: a password is required".
    user="$(ssh ${SSH_OPTS} "${VPS}" 'id -un')"
    echo "ERROR: ${WEB_ROOT} is missing or not writable by ${user}." >&2
    echo "Create it once as root on the VPS, then re-run this:" >&2
    echo "    install -d -o ${user} -m 0755 ${WEB_ROOT}" >&2
    exit 1
fi

echo "=== Syncing dist/ → ${VPS}:${WEB_ROOT} ==="
# --delete: The bundle is hash-named, so stale old bundles should go.
# index.html is replaced atomically last by rsync's default ordering.
rsync -a --delete ${SSH_OPTS:+-e "ssh ${SSH_OPTS}"} \
    "${WEB_DIR}/dist/" "${VPS}:${WEB_ROOT}/"

echo
echo "Frontend deployed (commit ${COMMIT})."
echo "Verify: ./bin/ut health"

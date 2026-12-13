#!/usr/bin/env bash
# Privileged code-deploy helper. Installed root-owned at
# /usr/local/sbin/unthread-deploy and exposed to the deploy admin via a
# NOPASSWD sudoers rule (deploy/sudoers.d/unthread-maint), so a routine
# deploy needs neither root SSH nor an interactive su.
#
#     sudo unthread-deploy
#
# What it does: The routine "ship new code" path:
#   1. git pull + uv sync + import smoke check, all AS THE unthread SERVICE
#      USER (not root): A poisoned dep compromises the service account, not
#      root.
#   2. systemctl restart unthread.service (the only genuinely-root action,
#      a fixed unit, no arbitrary code).
#
# What it deliberately does NOT do: install/refresh systemd unit files or the
# helper scripts themselves. Those are structural changes: Run
# deploy/install-units.sh via su when units/helpers actually change.

set -euo pipefail

UNTHREAD_USER="${UNTHREAD_USER:-unthread}"
UNTHREAD_CODE_DIR="${UNTHREAD_CODE_DIR:-/opt/unthread}"
UNTHREAD_DATA_DIR="${UNTHREAD_DATA_DIR:-/var/lib/unthread}"
UNTHREAD_SSH_KEY="${UNTHREAD_DATA_DIR}/.ssh/unthread_deploy"
UNTHREAD_GIT_SSH="ssh -i ${UNTHREAD_SSH_KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=${UNTHREAD_DATA_DIR}/.ssh/known_hosts"

if [ "$(id -u)" -ne 0 ]; then
    echo "unthread-deploy: must run as root (via: sudo unthread-deploy)" >&2
    exit 1
fi

# The import smoke runs `python -c` which only has the CWD on sys.path, so
# operate from the code dir (sudo preserves cwd).
cd "${UNTHREAD_CODE_DIR}"

echo "=== git pull (as ${UNTHREAD_USER}) ==="
sudo -u "${UNTHREAD_USER}" env GIT_SSH_COMMAND="${UNTHREAD_GIT_SSH}" \
    git -C "${UNTHREAD_CODE_DIR}" pull --ff-only

echo "=== uv sync (as ${UNTHREAD_USER}) ==="
sudo -u "${UNTHREAD_USER}" env UV_CACHE_DIR="${UNTHREAD_DATA_DIR}/.uv-cache" \
    uv sync --frozen --project "${UNTHREAD_CODE_DIR}"

echo "=== import smoke check (as ${UNTHREAD_USER}) ==="
sudo -u "${UNTHREAD_USER}" "${UNTHREAD_CODE_DIR}/.venv/bin/python" -c "
import config, server, genai_usage
import auth, auth.db, auth.users
import ingest, contacts, scope, thread, migrate, cache_media, prune_media
import embed_threads, merge_threads, summarize_threads, cluster_threads, disentangle
print('OK: all modules imported')
"

# Apply any additive schema changes BEFORE the restart, so the freshly-pulled
# server never starts against a DB missing a column it now selects. migrate.py is
# additive + idempotent (a no-op when the schema is already current), so it's safe
# on every deploy. Snapshot first (`ut backup`) before a deploy you know carries a
# schema change: Additive migrations are low-risk, but the DB is the durable archive.
echo "=== db migrate (additive/idempotent, as ${UNTHREAD_USER}) ==="
sudo -u "${UNTHREAD_USER}" "${UNTHREAD_CODE_DIR}/.venv/bin/python" \
    "${UNTHREAD_CODE_DIR}/migrate.py" --db "${UNTHREAD_DATA_DIR}/unthread.db"

echo "=== restart unthread.service ==="
systemctl restart unthread.service
systemctl --no-pager --lines=0 status unthread.service | head -4

# --- bridge sidecar (optional) ---------------------------------------------
# deploy.sh cross-compiles the Go capture bridge on the Mac (the VPS has no Go)
# and stages the binary here. Install it into place as the service user and
# restart the sidecar. All steps are cleanly skipped when the bridge isn't in use:
# no staged binary, and/or the unit not enabled → nothing happens.
BRIDGE_STAGED="${BRIDGE_STAGED:-/tmp/unthread-bridge.staged}"
BRIDGE_BIN="${UNTHREAD_CODE_DIR}/bin/unthread-bridge"
if [ -f "${BRIDGE_STAGED}" ]; then
    echo "=== install bridge binary → ${BRIDGE_BIN} ==="
    install -D -m 0755 -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" "${BRIDGE_STAGED}" "${BRIDGE_BIN}"
    rm -f "${BRIDGE_STAGED}"
fi
if systemctl is-enabled --quiet unthread-bridge.service 2>/dev/null; then
    echo "=== restart unthread-bridge.service ==="
    systemctl restart unthread-bridge.service
    systemctl --no-pager --lines=0 status unthread-bridge.service | head -4
fi
echo
echo "Deploy done."

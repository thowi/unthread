#!/usr/bin/env bash
# Cross-compile the Go capture bridge and stage the binary for the VPS.
#
#     bash deploy/build-bridge.sh <user@host>            # build + stage
#     bash deploy/build-bridge.sh <user@host> --verify   # after the remote deploy
#
# The VPS has no Go, so the sidecar binary is always built from the LOCAL tree,
# unlike the backend, NOTHING about the bridge comes from the origin pull. That's
# why every deploy path has to call this: A deploy that only pushes and pulls
# restarts the sidecar on its previously-installed binary and reports success, so
# the bridge silently stays behind. It did for one commit, which is why --verify
# exists: It compares the installed binary against the one just built and says so
# loudly on a mismatch, instead of leaving a green deploy hiding a stale sidecar.
#
# unthread-deploy (root, on the box) installs whatever is staged here into
# /opt/unthread/bin and restarts the unit. Static, pure-Go, no CGO.
# Skipped cleanly when `go` isn't installed here: The app deploy never depends on
# the bridge, and the sidecar keeps running what it has.
set -euo pipefail

TARGET="${1:?usage: build-bridge.sh <user@host> [--verify]}"
MODE="${2:-build}"
SSH_OPTS="${SSH_OPTS:-}"
UNTHREAD_CODE_DIR="${UNTHREAD_CODE_DIR:-/opt/unthread}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BRIDGE_STAGED="${BRIDGE_STAGED:-/tmp/unthread-bridge.staged}"
BRIDGE_LOCAL="${REPO_ROOT}/bridge/unthread-bridge.linux-amd64"

if ! command -v go >/dev/null 2>&1; then
    [ "${MODE}" = "--verify" ] || cat <<'EOF'
note: 'go' not found, skipping bridge build (app-only deploy; the bridge
      keeps running the previously-installed binary).
EOF
    exit 0
fi

if [ "${MODE}" = "--verify" ]; then
    echo "=== verify installed bridge matches the local build ==="
    want="$(shasum -a 256 "${BRIDGE_LOCAL}" | cut -d' ' -f1)"
    got="$(ssh ${SSH_OPTS} "${TARGET}" \
        "sha256sum ${UNTHREAD_CODE_DIR}/bin/unthread-bridge 2>/dev/null | cut -d' ' -f1")"
    if [ "${want}" = "${got}" ]; then
        echo "bridge OK (${want:0:12})"
        exit 0
    fi
    cat >&2 <<EOF

WARNING: the bridge sidecar is NOT the binary this deploy built.
  built:     ${want:-<none>}
  installed: ${got:-<none: not installed>}
The backend and SPA are live, but live capture (messages, receipts, unread) is
running older code. Re-run the deploy, or check unthread-deploy's bridge step.
EOF
    exit 0   # advisory: the app half really did deploy
fi

echo "=== build bridge (linux/amd64) ==="
( cd "${REPO_ROOT}/bridge" && GOOS=linux GOARCH=amd64 CGO_ENABLED=0 \
    go build -trimpath -ldflags="-s -w" -o "${BRIDGE_LOCAL}" . )

echo "=== stage bridge binary → ${TARGET}:${BRIDGE_STAGED} ==="
rsync -a ${SSH_OPTS:+-e "ssh ${SSH_OPTS}"} "${BRIDGE_LOCAL}" "${TARGET}:${BRIDGE_STAGED}"

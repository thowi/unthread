#!/usr/bin/env bash
# Structural install: The systemd unit + the root-owned helper scripts
# (unthread-maint, unthread-deploy). Run as root (via su) ONLY when these
# change: Routine code deploys go through `sudo unthread-deploy` and don't
# touch /etc.
#
#     sudo bash /opt/unthread/deploy/install-units.sh
#
# Idempotent.

set -euo pipefail

UNTHREAD_CODE_DIR="${UNTHREAD_CODE_DIR:-/opt/unthread}"

if [ "$(id -u)" -ne 0 ]; then
    echo "install-units.sh: must run as root (try: su, then bash $0)" >&2
    exit 1
fi

echo "=== systemd units ==="
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread.service" \
                /etc/systemd/system/unthread.service
# Nightly change-gated refine (oneshot + timer). The timer drives the service.
# The service itself is not enabled directly.
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread-refine.service" \
                /etc/systemd/system/unthread-refine.service
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread-refine.timer" \
                /etc/systemd/system/unthread-refine.timer
# Hourly interests pass (oneshot + timer), same shape. Separate from refine so a
# threading failure is not also a missed interest.
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread-interests.service" \
                /etc/systemd/system/unthread-interests.service
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread-interests.timer" \
                /etc/systemd/system/unthread-interests.timer
# The whatsmeow capture bridge: A sibling service that runs together with the app
# (same unthread user + .env). Installed here but NOT enabled automatically:
# starting it connects to WhatsApp, and its device must be linked once (deliberate,
# hard-to-reverse). See the pairing steps printed below.
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread-bridge.service" \
                /etc/systemd/system/unthread-bridge.service
systemctl daemon-reload
# Enable + start the nightly timer (idempotent). The backend service enablement
# is left to provisioning. Only the timer is (re)armed here.
systemctl enable --now unthread-refine.timer
systemctl enable --now unthread-interests.timer

echo "=== helper scripts (root-owned; the sudoers NOPASSWD targets) ==="
install -m 0755 -o root -g root "${UNTHREAD_CODE_DIR}/deploy/maint.sh" \
                /usr/local/sbin/unthread-maint
install -m 0755 -o root -g root "${UNTHREAD_CODE_DIR}/deploy/unthread-deploy.sh" \
                /usr/local/sbin/unthread-deploy

echo "=== shared pipeline lock (service-user-owned) ==="
# The backend service (user ${UNTHREAD_USER}) and unthread-maint / the refine timer
# (root, via flock) share this ONE advisory lock so runs can't overlap. Ensure it is
# owned by the service user so the service can open it: Unthread-maint's `flock`
# runs as root and would otherwise create it root-owned, which EACCES-ed (500'd) the
# service before it began opening the lock O_RDONLY. Fix ownership in place (don't
# swap the inode: A run may hold the flock), or create it fresh if absent.
UNTHREAD_USER="${UNTHREAD_USER:-unthread}"
UNTHREAD_DATA_DIR="${UNTHREAD_DATA_DIR:-/var/lib/unthread}"
LOCKFILE="${UNTHREAD_DATA_DIR}/pipeline.lock"
if [ -d "${UNTHREAD_DATA_DIR}" ]; then
    if [ -e "${LOCKFILE}" ]; then
        chown "${UNTHREAD_USER}:${UNTHREAD_USER}" "${LOCKFILE}"; chmod 0644 "${LOCKFILE}"
    else
        install -m 0644 -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" /dev/null "${LOCKFILE}"
    fi
    echo "lock: ${LOCKFILE} (owner ${UNTHREAD_USER}, mode 0644)"
fi

echo "=== bridge state dir (service-user-owned) ==="
# The capture bridge keeps its linked-device session DB + tripwire marker here
# (UNTHREAD_BRIDGE_DATA_DIR in unthread-bridge.service). 0700, owned by the service user.
BRIDGE_DIR="${UNTHREAD_DATA_DIR}/bridge"
if [ -d "${UNTHREAD_DATA_DIR}" ]; then
    install -d -m 0700 -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" "${BRIDGE_DIR}"
    echo "bridge dir: ${BRIDGE_DIR} (owner ${UNTHREAD_USER}, mode 0700)"
fi

# Bootstrap the bridge binary too: The routine path installs it via
# unthread-deploy, but that helper is only refreshed HERE, so on the very first
# setup, install the binary deploy.sh just staged (if present) to break the
# chicken-and-egg. Idempotent. Skipped when there's nothing staged.
BRIDGE_STAGED="${BRIDGE_STAGED:-/tmp/unthread-bridge.staged}"
if [ -f "${BRIDGE_STAGED}" ]; then
    echo "=== bridge binary (bootstrap install) ==="
    install -D -m 0755 -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" \
        "${BRIDGE_STAGED}" "${UNTHREAD_CODE_DIR}/bin/unthread-bridge"
    rm -f "${BRIDGE_STAGED}"
    echo "installed: ${UNTHREAD_CODE_DIR}/bin/unthread-bridge"
fi

echo "Installed unit + helpers. (sudoers for the admin: deploy/sudoers.d/unthread-maint)"
echo

# The pairing steps are for first-time provisioning only. Say so, rather than
# printing them on every re-run: This script re-runs whenever a structural file
# changes, and reading "link the device" next to an already-linked bridge looks
# like the session was just wiped. It never is: `install -d` only asserts the
# dir's mode/owner, and the session DB inside it is not touched.
BRIDGE_SESSION="${BRIDGE_DIR:-}/unthread-bridge-session.db"
if [ -s "${BRIDGE_SESSION}" ]; then
    echo "Capture bridge: already linked (session: ${BRIDGE_SESSION}), nothing to pair."
    echo "  State: $(systemctl is-enabled unthread-bridge 2>&1), \
$(systemctl is-active unthread-bridge 2>&1)"
else
    echo "Capture bridge (unthread-bridge.service) is installed but NOT linked."
    echo "To turn it on (one-time, links a device: Deliberate):"
    echo "  1. Ship the binary:   ./bin/ut deploy         (from the Mac; builds + installs it)"
    echo "  2. Enable + start:    systemctl enable --now unthread-bridge"
    echo "  3. Link the device:   open https://<app-host>/pair  (menu -> Link WhatsApp"
    echo "     device) and scan. While unpaired the service serves that QR page; once"
    echo "     linked it captures. Watch: journalctl -u unthread-bridge -f"
fi

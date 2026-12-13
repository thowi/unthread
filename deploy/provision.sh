#!/usr/bin/env bash
# One-time VPS provisioning for unthread. Idempotent: Re-running is safe
# (apt is already-installed-friendly, useradd skips if the user exists, the
# venv is only created if missing, systemd install copies fresh).
#
# Run as root on a Debian/Ubuntu VPS (tested on Debian 12). The repo is
# private, so create a read-only deploy key first (full walkthrough:
# docs/deployment-vps.md, "One-time prerequisites" step 1):
#
#     ssh root@vps.example.com
#     ssh-keygen -t ed25519 -f /root/.ssh/unthread_deploy -N "" -C unthread-vps-deploy
#     cat /root/.ssh/unthread_deploy.pub   # → add as a read-only Deploy Key on GitHub
#     GIT_SSH_COMMAND="ssh -i /root/.ssh/unthread_deploy -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
#         git clone git@github.com:you/unthread.git /tmp/unthread
#     cd /tmp/unthread && bash deploy/provision.sh
#
# provision.sh copies that key into the unthread user's home so unattended
# `unthread-deploy` pulls keep working.
#
# After this finishes:
#   - code at /opt/unthread/ (owned by unthread:unthread)
#   - data at /var/lib/unthread/ (owned by unthread:unthread, mode 0750)
#   - venv at /opt/unthread/.venv/ with deps installed
#   - unthread.service installed + enabled + running (empty DB is fine)
#   - apache modules enabled (vhost NOT yet enabled: Needs the cert)
#
# What's still left for you to do (see docs/deployment-vps.md):
#   1. Configure /var/lib/unthread/.env (secrets: Optional until auth/paid)
#   2. Issue/expand a TLS cert covering your hostname, then a2ensite
#   3. Seed data via the ingestion API (iterations 3-4)

set -euo pipefail

# ---------------------------------------------------------------------------
# Config knobs (override via env if you want a different layout)
# ---------------------------------------------------------------------------
UNTHREAD_USER="${UNTHREAD_USER:-unthread}"
UNTHREAD_CODE_DIR="${UNTHREAD_CODE_DIR:-/opt/unthread}"
UNTHREAD_DATA_DIR="${UNTHREAD_DATA_DIR:-/var/lib/unthread}"
# Web root for the static SPA that Apache serves. Deliberately under /var/www,
# NOT /var/lib (which holds the DB/media/.env and must never be web-served).
UNTHREAD_WEB_ROOT="${UNTHREAD_WEB_ROOT:-/var/www/unthread}"
# Private repo → clone over SSH with a read-only deploy key. Defaults to the
# origin of the clone this script runs from (the one in the steps above). Only
# the first run clones, so a re-run where git refuses to read it is fine.
UNTHREAD_REPO="${UNTHREAD_REPO:-$(git -C "$(dirname "$0")/.." remote get-url origin 2>/dev/null || true)}"
# Where the admin generated the deploy key. provision.sh copies it into the
# unthread user's home so unattended pulls keep working.
DEPLOY_KEY="${DEPLOY_KEY:-/root/.ssh/unthread_deploy}"
# The unthread user's copy of the key + the git-over-ssh command that uses it.
UNTHREAD_SSH_KEY="${UNTHREAD_DATA_DIR}/.ssh/unthread_deploy"
UNTHREAD_GIT_SSH="ssh -i ${UNTHREAD_SSH_KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=${UNTHREAD_DATA_DIR}/.ssh/known_hosts"
# Optional non-root admin who may run the maintenance/deploy helpers via
# NOPASSWD sudo. Leave empty to skip the sudoers rule (helpers stay root-only).
MAINT_USER="${MAINT_USER:-}"

# ---------------------------------------------------------------------------
# Sanity: Must be root, must be Debian-family.
# ---------------------------------------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    echo "provision.sh: must run as root (try: sudo bash $0)" >&2
    exit 1
fi
if ! command -v apt-get >/dev/null 2>&1; then
    echo "provision.sh: apt-get not found, this script targets Debian/Ubuntu" >&2
    exit 1
fi

log() { printf '\n=== %s ===\n' "$*"; }

# ---------------------------------------------------------------------------
# 1. System packages
# ---------------------------------------------------------------------------
# ffmpeg: cache_media.py transcodes video/audio previews. libjpeg/zlib etc.
# come in via Pillow's wheels, so no -dev headers needed for images.
log "Installing system packages"
apt-get update
apt-get install -y --no-install-recommends \
    git rsync ca-certificates curl sqlite3 openssl \
    python3 python3-venv python3-dev \
    build-essential libffi-dev libssl-dev \
    ffmpeg \
    apache2

# certbot: Only if genuinely missing, don't clobber a snap/pip certbot already
# driving renewals. We deliberately do NOT install python3-certbot-apache: The
# documented flow uses `certonly` (the vhost references the cert by path),
# never `certbot --apache` (which writes a competing :443 vhost).
if ! command -v certbot >/dev/null 2>&1; then
    apt-get install -y --no-install-recommends certbot
fi

# ---------------------------------------------------------------------------
# 1b. uv: The Python package + project manager (system-wide).
# ---------------------------------------------------------------------------
log "Installing uv"
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh \
        | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
fi
uv --version

# ---------------------------------------------------------------------------
# 2. Dedicated user + directories
# ---------------------------------------------------------------------------
log "Creating user '${UNTHREAD_USER}' + dirs"
if ! id -u "${UNTHREAD_USER}" >/dev/null 2>&1; then
    useradd --system \
            --home-dir "${UNTHREAD_DATA_DIR}" \
            --shell /usr/sbin/nologin \
            "${UNTHREAD_USER}"
else
    _cur_home="$(getent passwd "${UNTHREAD_USER}" | cut -d: -f6)"
    if [ "${_cur_home}" != "${UNTHREAD_DATA_DIR}" ]; then
        echo "NOTE: reusing existing '${UNTHREAD_USER}' account (home ${_cur_home});" \
             "repointing home → ${UNTHREAD_DATA_DIR}"
        usermod -d "${UNTHREAD_DATA_DIR}" "${UNTHREAD_USER}"
    fi
fi
install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0750 "${UNTHREAD_DATA_DIR}"
install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0755 "${UNTHREAD_CODE_DIR}"
# Data subdirs the app + pipeline write to (media cache, staged uploads,
# transient media source discarded after transcode).
install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0750 "${UNTHREAD_DATA_DIR}/media"
install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0750 "${UNTHREAD_DATA_DIR}/media-source"
install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0750 "${UNTHREAD_DATA_DIR}/staging"

# Web root for the static SPA. Created empty here so `a2ensite` doesn't warn
# about a missing DocumentRoot before the first frontend deploy. Owned by the
# deploy admin (MAINT_USER) when set, so the Mac's `deploy-frontend.sh` rsync
# needs no sudo. Otherwise root-owned (deploy-frontend.sh falls back to sudo).
# NOTE: An EMPTY web root makes the SPA's FallbackResource loop into a 500 until
# index.html is deployed, so deploy the frontend before browsing the site.
if [ -n "${MAINT_USER}" ]; then
    install -d -o "${MAINT_USER}" -m 0755 "${UNTHREAD_WEB_ROOT}"
else
    install -d -m 0755 "${UNTHREAD_WEB_ROOT}"
fi

# ---------------------------------------------------------------------------
# 2b. Deploy key for the unthread user (SSH clone of the private repo)
# ---------------------------------------------------------------------------
if printf '%s' "${UNTHREAD_REPO}" | grep -q '^git@'; then
    log "Installing deploy key for '${UNTHREAD_USER}'"
    if [ ! -f "${UNTHREAD_SSH_KEY}" ]; then
        if [ ! -f "${DEPLOY_KEY}" ]; then
            echo "ERROR: ${UNTHREAD_REPO} needs an SSH deploy key, but neither" >&2
            echo "  ${UNTHREAD_SSH_KEY} (unthread user) nor ${DEPLOY_KEY} (source) exists." >&2
            echo "Generate one and register the .pub on GitHub first:" >&2
            echo "  see docs/deployment-vps.md prerequisites, then re-run this script." >&2
            exit 1
        fi
        install -d -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0700 "${UNTHREAD_DATA_DIR}/.ssh"
        install -o "${UNTHREAD_USER}" -g "${UNTHREAD_USER}" -m 0600 \
            "${DEPLOY_KEY}" "${UNTHREAD_SSH_KEY}"
    fi
fi

# ---------------------------------------------------------------------------
# 3. Code checkout
# ---------------------------------------------------------------------------
log "Cloning / updating code at ${UNTHREAD_CODE_DIR}"
if [ -d "${UNTHREAD_CODE_DIR}/.git" ]; then
    sudo -u "${UNTHREAD_USER}" env GIT_SSH_COMMAND="${UNTHREAD_GIT_SSH}" \
        git -C "${UNTHREAD_CODE_DIR}" pull --ff-only
else
    [ -n "${UNTHREAD_REPO}" ] || { echo "ERROR: No git origin next to $0: Set UNTHREAD_REPO" >&2; exit 1; }
    sudo -u "${UNTHREAD_USER}" env GIT_SSH_COMMAND="${UNTHREAD_GIT_SSH}" \
        git clone "${UNTHREAD_REPO}" "${UNTHREAD_CODE_DIR}"
fi

# ---------------------------------------------------------------------------
# 4. Python venv + deps
# ---------------------------------------------------------------------------
log "Syncing venv via uv (creates ${UNTHREAD_CODE_DIR}/.venv if missing)"
sudo -u "${UNTHREAD_USER}" env UV_CACHE_DIR="${UNTHREAD_DATA_DIR}/.uv-cache" \
    uv sync --frozen --project "${UNTHREAD_CODE_DIR}"

# ---------------------------------------------------------------------------
# 4b. Empty DB schema (so /api/stats returns zeros on a fresh box)
# ---------------------------------------------------------------------------
# Only if the DB doesn't exist yet: NEVER overwrite a populated DB. Applies
# db/schema.sql (all CREATE ... IF NOT EXISTS), giving the backend the tables
# /api/stats queries. Real data lands later via the ingestion "commit", which
# re-applies the same schema idempotently.
if [ ! -f "${UNTHREAD_DATA_DIR}/unthread.db" ]; then
    log "Seeding empty DB schema at ${UNTHREAD_DATA_DIR}/unthread.db"
    sudo -u "${UNTHREAD_USER}" sqlite3 "${UNTHREAD_DATA_DIR}/unthread.db" \
        < "${UNTHREAD_CODE_DIR}/db/schema.sql"
else
    log "DB already exists at ${UNTHREAD_DATA_DIR}/unthread.db: Leaving it untouched"
fi

# ---------------------------------------------------------------------------
# 4c. Machine secrets: Auto-generate the ones with no human value
# ---------------------------------------------------------------------------
# SESSION_SECRET (signs the login session, must be STABLE across restarts, else
# every deploy logs you out) and UNTHREAD_INGEST_TOKEN (the bridge's bearer token)
# are just random strings: No reason to hand-pick them. Generate each into
# .env IF ABSENT (never overwrite an existing value), before the service starts,
# so the session key is stable from first boot. The human-chosen secrets
# (GOOGLE_OAUTH_*, OPERATOR_EMAIL) are still filled in by hand afterwards.
log "Ensuring machine secrets in ${UNTHREAD_DATA_DIR}/.env"
ENV_FILE="${UNTHREAD_DATA_DIR}/.env"
touch "${ENV_FILE}"
ensure_secret() {   # $1 = KEY: Append KEY=<random> only if not already set
    if grep -qE "^${1}=.+" "${ENV_FILE}"; then
        echo "  ${1} already set: Leaving it"
    else
        printf '%s=%s\n' "${1}" "$(openssl rand -hex 32)" >> "${ENV_FILE}"
        echo "  generated ${1}"
    fi
}
ensure_secret SESSION_SECRET
ensure_secret UNTHREAD_INGEST_TOKEN
chown "${UNTHREAD_USER}:${UNTHREAD_USER}" "${ENV_FILE}"
chmod 0600 "${ENV_FILE}"

# ---------------------------------------------------------------------------
# 5. systemd unit (always-on backend). No pipeline timer: The pipeline is
#    trigger-driven, run by the ingestion "commit" and by unthread-maint.
# ---------------------------------------------------------------------------
log "Installing systemd unit"
install -m 0644 "${UNTHREAD_CODE_DIR}/deploy/systemd/unthread.service" \
                /etc/systemd/system/unthread.service
systemctl daemon-reload

# The backend refuses to start (and restart-loops) until the Google client vars
# are in /var/lib/unthread/.env (config.check_auth_config). It comes up once
# they are filled in and the service restarted. See "Next steps" below.
systemctl enable --now unthread.service || true

# ---------------------------------------------------------------------------
# 5b. Maintenance + deploy helpers + optional NOPASSWD sudoers rule
# ---------------------------------------------------------------------------
# Install to ROOT-OWNED paths (unthread must not be able to write them: The
# sudoers rule trusts them). If MAINT_USER is set, grant that login NOPASSWD
# sudo for the helpers only.
log "Installing maintenance + deploy helpers"
install -m 0755 -o root -g root "${UNTHREAD_CODE_DIR}/deploy/maint.sh" \
                /usr/local/sbin/unthread-maint
install -m 0755 -o root -g root "${UNTHREAD_CODE_DIR}/deploy/unthread-deploy.sh" \
                /usr/local/sbin/unthread-deploy
if [ -n "${MAINT_USER}" ]; then
    sed "s/{{MAINT_USER}}/${MAINT_USER}/g" \
        "${UNTHREAD_CODE_DIR}/deploy/sudoers.d/unthread-maint" \
        > /etc/sudoers.d/unthread-maint
    chmod 0440 /etc/sudoers.d/unthread-maint
    visudo -cf /etc/sudoers.d/unthread-maint
    echo "  sudoers: ${MAINT_USER} may run 'sudo unthread-maint <cmd>' + 'sudo unthread-deploy'"
else
    echo "  (MAINT_USER unset: Helpers installed root-only; no sudoers rule)"
fi

# ---------------------------------------------------------------------------
# 6. Apache modules (vhost NOT enabled yet: Needs hostname + cert)
# ---------------------------------------------------------------------------
log "Enabling Apache modules"
a2enmod ssl proxy proxy_http rewrite headers
systemctl reload apache2 || true

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
UNTHREAD_INGEST_TOKEN_VAL="$(grep '^UNTHREAD_INGEST_TOKEN=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
cat <<EOF

================================================================
provision.sh complete.

Code:      ${UNTHREAD_CODE_DIR}
Data dir:  ${UNTHREAD_DATA_DIR}
User:      ${UNTHREAD_USER}
Backend:   http://127.0.0.1:8770  (systemctl status unthread.service)

SESSION_SECRET + UNTHREAD_INGEST_TOKEN were auto-generated into ${ENV_FILE}.
The bridge reads this UNTHREAD_INGEST_TOKEN from the same .env:

    ${UNTHREAD_INGEST_TOKEN_VAL}

Next steps (see docs/deployment-vps.md):

  1. Add the human-chosen secrets to the SAME .env (do NOT recreate it: That
     would wipe the generated SESSION_SECRET/UNTHREAD_INGEST_TOKEN). Fill in
     GOOGLE_OAUTH_CLIENT_ID/SECRET/REDIRECT_URL + OPERATOR_EMAIL, then restart
     (the backend refuses to start until the client ID, secret and
     OPERATOR_EMAIL are set):
       sudo -u ${UNTHREAD_USER} \${EDITOR:-nano} ${UNTHREAD_DATA_DIR}/.env
       sudo systemctl restart unthread.service

  2. Set up the Apache vhost (needs a TLS cert covering the hostname):
       HOST=app.example.com        # ServerName
       CERT=YOUR-PRIMARY-DOMAIN    # certbot --cert-name (=\$HOST if dedicated)
       sudo cp ${UNTHREAD_CODE_DIR}/deploy/apache/unthread.conf \\
           /etc/apache2/sites-available/unthread.conf
       sudo sed -i "s/{{UNTHREAD_HOSTNAME}}/\${HOST}/g; s/{{LE_CERT_NAME}}/\${CERT}/g" \\
           /etc/apache2/sites-available/unthread.conf
       # → issue or expand a cert covering \$HOST, then:
       sudo a2ensite unthread.conf   # enable only after the cert exists
       sudo apache2ctl configtest && sudo systemctl reload apache2

  3. From the Mac, seed data through the ingestion API (iterations 3-4), then:
       sudo unthread-maint refine    # paid: Estimate + confirm first
================================================================
EOF

# unthread: VPS deployment design

Status: **in progress** (landing over several iterations). Sibling to
[threading-design.md](threading-design.md).

## Why

unthread historically ran entirely on the local Mac: Backup → extract →
analyze → serve, all local. That's fine for MVP/debugging but useless from
another computer or the phone. This moves **storage + pipeline + serving +
frontend to the VPS** (`https://app.example.com`), keeping **only the
iPhone backup + WhatsApp extraction on the Mac** (those need `idevicebackup2`
and the local backup tree). The Mac **pushes new data to the VPS over an authed
HTTP ingestion API**. Browser clients (laptop, phone) authenticate via **Google
login**.

The existing `~/Code/news` service on the same VPS is a mature, near-identical
template (FastAPI + React + uv + SQLite + systemd + Apache + fastapi-users
Google OAuth). This deployment mirrors its kit and adapts names/paths.

## Key decisions

- **Transport Mac→VPS: HTTP upload/ingestion API** (not rsync). The headless
  uploader authenticates with a **service bearer token**, distinct from the
  browser Google auth.
- **Initial seed: Regenerate from raw JSON on the VPS** (not DB transfer). The
  seed reuses the *same* ingestion API as the daily flow: Upload the full
  current export, then run the pipeline on the VPS. This re-pays Gemini once to
  rebuild embeddings + summaries/labels (a few dollars, under the agreed bar,
  precise estimate + confirmation before the paid step, per `CLAUDE.md`).
- **Auth: Fastapi-users + Google OAuth**, operator-only (`OPERATOR_EMAIL`),
  cookie session backed by a revocable DB strategy: Copied from news.
- **CHEAP/PAID split preserved:** the ingestion "commit" auto-runs `analyze.sh`
  (deterministic, free except its cached summarize step). `refine.sh` (the
  heavy paid passes) stays **manual** via a maint helper, so spend stays visible.

## Target architecture

```
  MAC (unchanged core)                         VPS (app.example.com)
  ┌───────────────────────────┐                ┌──────────────────────────────────┐
  │ backup_and_extract.sh      │                │ Apache :443  (TLS, reverse proxy) │
  │  idevicebackup2 (WiFi)     │                │   / → /var/www/unthread (SPA)   │
  │  whatsapp-chat-exporter    │   HTTPS POST   │   /api /auth → 127.0.0.1:8770     │
  │  → result/*.json + media   │  ───────────►  │ unthread.service (uvicorn)      │
  │  + WhatsApp contact DBs     │  (bearer tok)  │   FastAPI + fastapi-users (auth)  │
  │ upload_to_vps.sh (NEW)     │                │   /api/ingest/*  (NEW)            │
  └───────────────────────────┘                │   pipeline: analyze.sh (auto,¢)   │
                                                │            refine.sh (manual,paid)│
   Browser (laptop/phone) ──Google login──►     │   /var/lib/unthread/{db,media,  │
                                                │      staging,.env}                │
                                                └──────────────────────────────────┘
```

VPS layout (mirrors news):

- Code: `/opt/unthread/` (git checkout, `unthread:unthread`).
- Data: `/var/lib/unthread/` (`unthread.db`, `media/` cache, `staging/`,
  `.env`, deploy key): Mode 0750.
- Static SPA: `/var/www/unthread/` (rsync'd `web/dist`).
- Backend listens on `127.0.0.1:8770`. Apache terminates TLS and proxies `/api`
  + `/auth`.

## One-time prerequisites

1. **GitHub repo + deploy key.** Repo `git@github.com:you/unthread.git`
   exists. Push `main`, generate a read-only ed25519 deploy key on the VPS,
   register the `.pub` as a Deploy Key: 1:1 with the news `provision.sh`
   git-pull flow.
2. **DNS: Already done.** `*.example.com` is a wildcard → `203.0.113.10` (same VPS
   as news), so `app.example.com` already resolves.
3. **GCP OAuth web client** for unthread: Authorized redirect URI
   `https://app.example.com/auth/google/callback`. Separate from news.
4. **TLS cert** covering `app.example.com`: Wildcard *DNS* does not imply a
   wildcard *cert*, so Let's Encrypt still needs this host explicitly. Fold it
   into the existing multi-domain cert (`certbot ... --cert-name <primary> -d ...
   -d app.example.com`) or issue a dedicated one, using `certonly` /
   `--authenticator standalone` (never `--apache`), per news README step 4.

## Iterations

### 1: VPS skeleton + deploy kit (no data, no auth)
Empty `https://app.example.com` serving the built SPA + `/api/health` over
HTTPS. Establishes the deploy/operate loop. Deliverables: The `deploy/` kit
(`provision.sh`, `deploy.sh`, `unthread-deploy.sh`, `deploy-frontend.sh`,
`install-units.sh`, `maint.sh`, `env.example`, `apache/unthread.conf`,
`systemd/unthread.service`, `sudoers.d/unthread-maint`). No code changes:
`server.py` already boots via `uvicorn server:app` and reads `UNTHREAD_DB` /
`UNTHREAD_MEDIA_*` from env. The systemd unit sets those + reads secrets from
`EnvironmentFile=/var/lib/unthread/.env`. No pipeline timer (the pipeline is
trigger-driven: Iteration 3). `provision.sh` seeds an **empty** `db/schema.sql`
into `/var/lib/unthread/unthread.db` if absent (never overwriting a
populated DB), so `/api/stats` returns zeros immediately on a fresh box.

### 2 (Auth (Google login, operator-only)) **done (code)**
`auth/` copied from news (fastapi-users + cookie/DB session + OIDC-userinfo
Google client) into a separate `auth.db` beside the main DB. Operator-only:
`UserManager.oauth_callback` rejects any Google account whose email isn't
`OPERATOR_EMAIL`, *before* a user row is created. Deps added
(`fastapi-users[sqlalchemy]`, `httpx-oauth`) and locked.

The wall is **on by default** (`config.AUTH_ENABLED`). With the wall on, the
server refuses to start until `GOOGLE_OAUTH_CLIENT_ID/SECRET` and
`OPERATOR_EMAIL` are set. Local dev opts out explicitly with
`UNTHREAD_REQUIRE_AUTH=0`, which leaves every route open. When on, every `/api` data route requires the operator session via
`dependencies=[Depends(current_active_user)]`.
`/api/health` stays open for uptime checks. `server.py` runs
`create_db_and_tables()` + `bootstrap_operator()` on startup and mounts `/auth`.
Frontend: The shared fetch layer bounces any `401` through Google sign-in
(`startGoogleLogin` → `/auth/google/authorize` → consent → back). Apache already
proxies `/auth` (iteration 1 vhost). The Vite dev proxy forwards `/auth` too.

**Still needs the operator (deferred):** create the GCP OAuth web client
(redirect `https://app.example.com/auth/google/callback`) and put
`GOOGLE_OAUTH_CLIENT_ID/SECRET`, `SESSION_SECRET`, `OPERATOR_EMAIL` in
`/var/lib/unthread/.env`. Until then the wall can't be exercised end-to-end
(verified in code: Walled mode returns `401` on `/api/topics`, `200` on
`/api/health`, open mode returns `200` on both).

### 3 (HTTP ingestion API + VPS pipeline wiring) **done (code)**
*(Removed 2026-12-09: The phone path is retired, so the file and commit routes
and `INGEST_TOKEN` are gone. The bridge's `/api/ingest/wa-web*` routes remain.)*

Authed, resumable, idempotent upload path that lands raw data and triggers the
free pipeline. Service bearer token (`INGEST_TOKEN`, its own auth, NOT behind
the Google wall, endpoints 503 until it's set). New `api/ingest.py` router,
mounted in `server.py`:

- `PUT /api/ingest/file/{relpath}`: Streams one file into `MEDIA_ROOT/<relpath>`
  (the raw tree the pipeline reads: `result/*.json`, media under `<media_base>/`,
  the WhatsApp DBs under `wa-dbs/`). **Resumable + idempotent:** skips when the
  target already exists with the same size and (when the client sends
  `X-Content-Sha256`) hash. Otherwise streams to a temp file and atomically
  renames it in. A post-write hash mismatch is a `400` (client retries).
  Path-traversal outside `MEDIA_ROOT` is refused.
- `POST /api/ingest/commit`: Body is a manifest (`path`+`size`[+`sha256`]) plus
  `run` (`analyze` default, or `none` to verify only). Verifies every promised
  file is present with the right size. Any missing/mismatched → `committed:false`
  with the list, so the client re-PUTs just those and retries (**resume**, no DB
  touch). Then runs `analyze.sh` under a non-blocking `flock`
  (`staging/pipeline.lock`, a second concurrent commit → `409`) and returns the
  return code + fresh stats (messages/chats/threads/latest ts) + a log tail.

`contacts.py` gained a **`--wa-dir DIR`** mode (reads `ChatStorage.sqlite` +
`ContactsV2.sqlite` straight from a directory: No iOS backup to reconstruct on
the VPS). `analyze.sh` passes it automatically when `$UNTHREAD_WA_DIR` is set
(unset on the Mac → the local backup finder, unchanged). `refine.sh` (paid) is
exposed only as `sudo unthread-maint refine`: Never auto-run.

**Big first seed uses `unthread-maint analyze`, not the HTTP commit:** the
one-time ~2 GB media transcode can far exceed Apache's proxy timeout, so for the
seed (iteration 4) upload all files, then run the pipeline directly on the box.
Daily incremental commits are small and finish well within the timeout.

Verified locally (TestClient, empty schema DB + temp tree): Token auth (401),
resume-skip, hash-mismatch (400), traversal guard (unit), manifest verification
(missing listed), `run=none` stats, and a real `run=analyze` commit that ingests
messages and returns `returncode 0`.

### 4: Initial seed + full regenerate
Upload the entire current export through the API. `commit` runs `analyze.sh`.
Then `unthread-maint refine` (paid: Estimate + confirm first, report actuals
via `genai_usage.log_report`). Verify topics/threads/media/search end-to-end
against the live site.

### 5 (Mac client cutover) **done (code)**
*(Removed 2026-12-09: `upload_to_vps.py` and the `--upload` flag are gone with
the phone path.)*

New `upload_to_vps.py` (stdlib only, like `ingest.py`): After extraction it
diffs against a local state file (`~/.local/state/unthread/vps_upload_state.json`
- per-file `size`/`mtime`/`sha256`), so only new/changed files are sent. It PUTs
each (per-chat JSON + media + the two WhatsApp DBs, located from the iOS backup
and mapped under `wa-dbs/`) with an `X-Content-Sha256` header over a single
persistent (keep-alive) HTTPS connection, persisting state per file (resumable),
then `POST /api/ingest/commit`. Wired into
`backup_and_extract.sh` behind `--upload` (**off by default** until the VPS is
live, needs `$UNTHREAD_VPS_URL` + `$UNTHREAD_INGEST_TOKEN`), soft-guarded so
an upload failure never fails the backup run, and the macOS completion
notification gains the VPS commit stats.

Verified against a **live local server** (uvicorn + the iteration-3 API): A fresh
run uploads + commits (messages land, `rc=0`), and a second run is fully
idempotent (0 uploaded, still commits). Local serving stays available for
dev/offline debugging (with `UNTHREAD_REQUIRE_AUTH=0`, and upload is off
without config).

**Real cutover still needs the live VPS** (iteration 4) to point
`$UNTHREAD_VPS_URL` at.

## Operating the VPS

Everything routine is one verb from the Mac via [`bin/ut`](../bin/ut): A thin
dispatcher over the pieces below (SSH + the NOPASSWD helpers + the local SPA
build). No root, no remembering which script. Add `bin/` to `PATH` (or run
`./bin/ut`).

- **Deploy (99% of changes):** `ut deploy`, test SPA → push HEAD → build SPA → `sudo
  unthread-deploy` (git pull + `uv sync --frozen` + import smoke + **`migrate.py`**
  + restart, as the `unthread` user) → rsync `web/dist` → health check. The
  migrate step is additive + idempotent and runs *before* the restart, so a pulled
  server never starts against a DB missing a column it selects (no downtime window).
  Ships both halves every time (cheap over-deploy). It **warns** when a deploy
  touched systemd units / helper scripts / sudoers: Those are the structural tier
  below. Snapshot first (`ut backup`) before a deploy you know carries a schema
  change: Additive migrations are low-risk, but the DB is the durable archive.
- **Ops:** `ut analyze` (deterministic pipeline, cents), `ut refine [--full]` (paid, cents),
  `ut backup`, `ut logs [N] [SINCE [UNTIL]]`, `ut status`, `ut health`.
- **App feedback:** `ut feedback` prints the notes filed from the app's own
  hamburger menu, oldest first, each with the screen it was written on. This is
  the only place they exist: The app never reads them back and the repo does not
  list them. `ut feedback-done <id>` deletes one, once it is built or rejected.
  No undo, and shipping the work does not clear the note.
- **Structural tier (rare, real root):** `ut units` prints the one command,
  `su -c 'bash /opt/unthread/deploy/install-units.sh'`. This installs systemd
  units + the root-owned helper scripts + sudoers + the pipeline lock. It stays
  behind real root on purpose (it writes root-owned files, so it can't go
  through the NOPASSWD helpers).

Under the hood `ut` calls the same things you can still run directly: `sudo
unthread-deploy`, `sudo unthread-maint
{status|restart|logs|backup|analyze|refine|refine-if-changed}`, and
`deploy/install-units.sh`. The deploy itself lives in `ut` now,
`deploy/deploy.sh` is a shim that forwards to `ut deploy`.
- Secrets: `/var/lib/unthread/.env` (mode 0600, owned by `unthread`), read by
  systemd `EnvironmentFile`. Never committed. `provision.sh` **auto-generates the
  machine secrets** (`SESSION_SECRET`, `UNTHREAD_INGEST_TOKEN`) into it if absent:
  Never overwriting, and prints `UNTHREAD_INGEST_TOKEN` for the bridge. Only the
  human-chosen values (`GOOGLE_OAUTH_*`, `OPERATOR_EMAIL`) are filled in by hand.
  Edit the existing `.env`: Don't recreate it from `env.example`, or you'd wipe the
  generated secrets.

## Cost

- Iterations 1-3: **$0** API (deploy/auth/plumbing).
- Iteration 4 paid regenerate: **a few dollars** one-time. Estimate + confirm before
  running. Report actuals.
- Ongoing daily: `analyze.sh` cents/run (summarize only, cached). `refine.sh` on
  your cadence (cents/run, cached).

## Backlog (post-launch, non-blocking)

*(Done: Uploader HTTP keep-alive, `upload_to_vps.py` now reuses one persistent
connection across all files, so a full seed no longer pays ~20k TCP+TLS
handshakes. Parallelism / HTTP-2 remain unnecessary for a single-user tool.)*

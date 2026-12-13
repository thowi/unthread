# unthread-bridge: WhatsApp protocol-client bridge

A headless WhatsApp **multi-device companion** (built on
[whatsmeow](https://github.com/tulir/whatsmeow)) that captures your messages and
pushes them to the unthread VPS via `POST /api/ingest/wa-web`. It is the live
ingestion source, alongside the iPhone backup.

Its reason to exist: Archive WhatsApp history **without keeping a browser tab
open**. It links as its own device and runs unattended on the VPS. A private library evaluation note covers why whatsmeow, the ban-risk
analysis, and how this fits the overall plan.

## Status

**Live since 2026-07-17.** It superseded the Chrome extension that used to hold
this role, which was deleted on 2026-08-07 once the bridge became a strict
superset of it (see "What it replaced" below).

## What it does, and deliberately does not

- **Captures** incoming + outgoing messages (live) and the on-link history-sync
  backfill, shapes them (`shape.go`), and POSTs the
  `{chats, contacts, unread, groups}` envelope. Reactions and delivery/read
  receipts post separately, since each targets an already-ingested message by
  wire id.
- **Dedups for free.** The server keys every message on
  `(chat_id, from_me, key_id)`, so bridge-sourced messages coexist with the
  phone without duplication: That's the whole point of the composite key.
- **Capture always. Writing is gated.** Capture needs no flag. The two paths that
  touch the live account are each dark by default: Outbound send
  (`UNTHREAD_BRIDGE_ALLOW_SEND`, [`send.go`](send.go)) and read-state write-back
  (`UNTHREAD_BRIDGE_ALLOW_READ`, [`mark.go`](mark.go)): See
  `docs/wa-readstate-writeback.md`.
- **No presence.** It doesn't broadcast online/last-seen, to keep its footprint
  minimal.

## What it replaced

Until 2026-08-07 there was a second client of this same ingest endpoint: A
Chrome extension (MV3) that scraped an open `web.whatsapp.com` tab. It was
deleted once the bridge became a strict superset of it. The comparison that
justified the deletion, kept as the record:

**Where the bridge was ahead** (the reason it was built): It's **headless**, no
`web.whatsapp.com` tab has to stay open on some machine. It keeps capturing while
your phone is offline, and on pairing it pulls a **deeper history-sync backfill**
than the page ever had loaded.

**Where the extension was ahead: Nowhere, as of 2026-07-28.** Both gaps that
justified keeping it around closed, and the bridge captures things the extension
never could.

| Capability | Extension | Bridge |
|---|---|---|
| **Media bytes** | ✅ `downloadAndMaybeDecrypt`, image/audio only | ✅ `Client.Download` → `PUT /api/ingest/wa-web/media`, every kind, size-capped ([`media.go`](media.go)) |
| **Read-state write-back** | ✅ `markUnread`/`sendSeen` | ✅ app-state `markChatAsRead`, gated by `UNTHREAD_BRIDGE_ALLOW_READ` ([`mark.go`](mark.go)) |
| **Group metadata** (member count, announce flag) | ⬜ never captured | ✅ `GetJoinedGroups` + `events.GroupInfo` ([`group.go`](group.go)) |
| **Message edits** | ⬜ | ✅ re-addressed to the original's key ([`shape.go`](shape.go)) |
| **Reactions** | ⬜ emoji + count only, via the phone backup | ✅ live, with the reactor's JID |
| **Delivery/read receipts** (✓✓ ticks) | ⬜ never captured | ✅ per recipient, live ([`receipt.go`](receipt.go)) |
| **Polls / location / contact cards / events / invites** | ⬜ dropped | ✅ archived as text |

The one thing the phone backup still holds that the bridge does not is history
older than the pairing's history-sync window. That is not a bridge gap: The
backup is the archive of record for everything before the bridge existed.

Media downloading is a *read*, so it keeps the bridge read-only. Read-state
write-back is the single write path. See `docs/wa-readstate-writeback.md`.

### Would another library (Baileys, …) do better? No.

whatsmeow covers everything above (function names verified in
the private library evaluation note). Baileys has a comparable surface
(`downloadMediaMessage`, `readMessages`, `chatModify`, `groupMetadata`) but a
heavier Node runtime, a flakier auth-persistence story, and a higher-profile
fingerprint: A strictly worse operational fit for zero capability gain.

## The ban tripwire (the safety feature)

`tripwire.go` is why a headless protocol client is acceptable against a primary
account. WhatsApp enforcement surfaces as typed whatsmeow events. The instant one
arrives the bridge:

1. disables auto-reconnect, then disconnects (so it can't loop into a ban).
2. Writes a marker file (`unthread-bridge.tripped`): On the next start the daemon
   **refuses to run** until a human removes it.
3. Exits `42`, which the systemd unit is told **not** to auto-restart
   (`RestartPreventExitStatus=42`).

Trip events: `TemporaryBan`, `LoggedOut`, `ConnectFailure`, `ClientOutdated`,
`StreamReplaced`. The fastest *manual* cut is still unlinking the device on your
phone (Settings → Linked devices). The tripwire is the automated backstop.

## Build

```sh
cd bridge
go build -o unthread-bridge .    # pure Go (modernc SQLite), no CGO
go test ./...
```

## How it's deployed: Together with the app

On the VPS the bridge runs as a **sibling systemd service of the web app**, not a
separate stack: Same `unthread` user, same code checkout, and the **same
`/var/lib/unthread/.env`**. That's the key simplification: The bridge reads
`UNTHREAD_INGEST_TOKEN` straight from the app's env, so there's **no second
secret**. It POSTs to the backend directly at `127.0.0.1:8770` (skipping
Apache/TLS).

The whole thing ships through the app's own deploy: `./bin/ut deploy`
cross-compiles this binary on your Mac (the VPS has no Go), stages it, and
`unthread-deploy` installs it to `/opt/unthread/bin/unthread-bridge` and restarts
`unthread-bridge.service`. The unit is `deploy/systemd/unthread-bridge.service`.
`deploy/install-units.sh` installs it (one-time, via su). See "Run as a service".

On startup the daemon does an authenticated preflight POST and **fails fast** on
a bad URL/token, so a misconfig never links a device and then silently drops
messages.

### Configure (standalone / local dev)

To run the bridge *outside* the app's deploy (e.g. locally, or on another host),
set the env yourself: `bridge.env.example` documents every knob. Minimum:

```sh
export UNTHREAD_BRIDGE_BASE_URL=https://app.example.com
export UNTHREAD_BRIDGE_TOKEN=<same as server UNTHREAD_INGEST_TOKEN>
export UNTHREAD_BRIDGE_DATA_DIR=/var/lib/unthread-bridge
```

## Pair (one-time, interactive: Links a device)

This is the only step that touches your account's device list. After it succeeds
the session is saved to `unthread-bridge-session.db`. Subsequent runs (and the systemd
service) connect automatically. Two ways to do it:

**Terminal QR** (simplest when you're at the machine):

```sh
./unthread-bridge -pair
# Scan the QR: WhatsApp -> Settings -> Linked devices -> Link a device
```

**From the web app** (`/pair`, no SSH: The intended VPS flow). The service runs
with `UNTHREAD_BRIDGE_WEB_ADDR=127.0.0.1:8088` set (baked into the unit), so when it has no
session it serves a live pairing status on localhost. The SPA's `/pair` page renders
the QR from it, with the FastAPI app relaying the status behind the Google login at
`/api/pair/status` (see `BRIDGE_PAIR_URL` in `config.py`). It's surfaced in the
header menu as "Link WhatsApp device". So on the VPS, once the service is enabled
(see "Run as a service"): Open `https://<your-app-host>/pair`, scan, done. It flips
to a linked state and the daemon proceeds to capture. Re-linking later is the same
page.

The QR is carried in the status poll as a `data:` URI (not a separate image
request), so it needs no extra route and refreshes through WhatsApp's ~20s code
rotation on its own.

## Run as a service

On the VPS the bridge is a sibling of the web app (see "How it's deployed"):
`deploy/systemd/unthread-bridge.service`, run as the **`unthread`** user with
state in **`/var/lib/unthread/bridge`**, reading the app's `.env`. It restarts on
ordinary crashes (and to re-serve a fresh pairing QR while unpaired) and halts on a
tripwire exit (42).

```sh
# One-time structural install (via su), installs the unit + state dir:
sudo bash /opt/unthread/deploy/install-units.sh
# Ship the binary (from your Mac; folded into the app deploy):
./bin/ut deploy
# Turn it on, then link the device at /pair:
sudo systemctl enable --now unthread-bridge
journalctl -u unthread-bridge -f
```

## Files

| File | Role |
|------|------|
| `main.go` | wiring: Config, session store, pairing, event dispatch, run loop |
| `shape.go` | message → ingest envelope (defines its shape) |
| `shape_test.go` | parity unit tests for the shaping/dedup logic |
| `ingest.go` | batching + authenticated POST to `/api/ingest/wa-web` |
| `status.go` | while unpaired, serves the QR link state as JSON at `/status` (the app's `/pair` page renders it) |
| `tripwire.go` | ban detection → halt-and-stay-halted |
| `config.go` | environment-driven config |

## Known limitations (first cut)

- **Live group-chat titles** for groups that appear *only* via the bridge (never
  in a phone backup or history sync) are left null. The phone backup and the
  history-sync `Conversation.Name` cover the common cases. A lazy
  `GetGroupInfo` resolver is a straightforward follow-up.
- **Media bytes** for HISTORY-SYNC messages are metadata-only: The message is
  archived, the bytes come from the phone-backfill path. Live media *is*
  downloaded ([`media.go`](media.go), since 2026-07-25).

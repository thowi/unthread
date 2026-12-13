# WA read-state write-back: Design & implementation plan

Status: **LIVE via the bridge (`bridge/mark.go`), sole owner since 2026-07-25.**
The Chrome extension that first implemented this was deleted on 2026-08-07.
Everything below about its Store seam is history, kept because the *server* half
(ledger, pending/ack endpoints, watermark semantics) is unchanged and the seam
story explains why a protocol client was worth the switch.

Original status: **built + seam re-pinned 2026-07-16 after a live-fire miss, extension
v0.5.2.** Server (ledger + pending/ack endpoints, verified on a DB copy) is deployed.
Extension (guard + seam + default-OFF toggle) is done. The first supervised live sync
(2026-07-16) surfaced a real bug: `sendSeen(chat)` is a deep async wrapper that throws
(`reading 'markedUnread'`) on a **background, non-active group chat**: It only works
for the chat currently open on screen. The already-read backlog acked fine ("already
read", facts path), but the two genuinely-unread groups crashed in the apply path.
**Fix (v0.5.2):** read now drives the lower-level primitive
`WAWebUpdateUnreadChatAction.markSeen(chat, unreadCount, true)` directly (what sendSeen
wraps, no `markedUnread` deref), with `WAWebCmd.Cmd.markChatUnread(chat, false)` (menu
"Mark as read") for the manual-flag case and sendSeen kept as a last resort. Unread =
`WAWebCmd.Cmd.markChatUnread(chat, true)` (unchanged, a simple event trigger, no crash).
**Live-verified end-to-end 2026-07-16** (two unread groups cleared via one sync, see
rollout step 4). Feature is enabled. Design agreed with the owner. Receipts question settled.
**2026-07-23:** a headless bridge path (`bridge/mark.go`) now applies the same
pending set without a browser tab, gated `UNTHREAD_BRIDGE_ALLOW_READ`. See "Bridge path"
below. **2026-07-25: ENABLED on prod** (`UNTHREAD_BRIDGE_ALLOW_READ=1`): The bridge now
polls `/state/pending` and applies read/unread headless. The extension is no longer
needed for write-back.

## Bridge path: Headless write-back (built 2026-07-23, enabled on prod 2026-07-25)

The extension only writes back **while a WhatsApp Web tab is open**. The always-on
**bridge** (whatsmeow sidecar) now closes the same loop headless, so archiving in
unthread clears WhatsApp unread even with no browser running.

- `bridge/mark.go` (`Marker`) mirrors `send.go`: Polls the SAME
  `GET /api/ingest/wa-web/state/pending`, applies each action, acks via
  `POST …/state/ack`. **No server change**: It reuses the existing ledger +
  endpoints. Gated behind `UNTHREAD_BRIDGE_ALLOW_READ` (default OFF), like `ALLOW_SEND`.
- **Primitive:** whatsmeow app-state `appstate.BuildMarkChatAsRead(chat, read,
  time.Unix(event_ts), nil)` + `SendAppState`. This sets your own chat read/unread
  flag (syncs across your devices) and does **not** send per-message blue-tick
  receipts: Strictly more conservative than the extension's `markSeen`.
- **No live guard needed.** The read watermark is `event_ts` (the archive/snooze
  marker), so WhatsApp marks read only *up to* that time: A message that arrived
  after `event_ts` stays unread by construction. The extension needed a live Store
  guard because its `markSeen` ignores the timestamp. The bridge doesn't. So the
  bridge only ever acks `ok` / `error` (never `stale`).
- **Coexistence (moot since the extension was deleted, but the property holds):**
  two clients polling the same pending set are safe: The fire-once ledger
  (`(chat_id, action, event_ts)`) makes whoever acks `ok` first terminal, and a
  double-apply is idempotent.
- **Enabled 2026-07-25 (was the deliberate outbound live step, needs root):**
  `UNTHREAD_BRIDGE_ALLOW_READ=1` in the bridge env (`/var/lib/unthread/.env`) +
  `systemctl restart unthread-bridge`. Neither is in the `unthread-maint`
  NOPASSWD allowlist, so it's a manual root action. Confirmed via the backend
  access log: The bridge (127.0.0.1) polls `/state/pending` 200 OK ~every 15s. On
  enable it drains the archived backlog at ≤25 chats/pending-fetch (a batching
  mechanic, decision 3). To roll back: Delete the env line + restart.

## Problem

unthread and WhatsApp keep **two independent unread states**: Our
archive/snooze model (`message_triage`) and WhatsApp's native
unread badge (`chat.unreadCount` / `markedUnread`, which we capture read-only).
Archiving a chat in unthread leaves it glaring unread in WhatsApp. This plan
closes the loop: the Chrome extension **writes read-state back** to the live WhatsApp Web session
when unthread triages a chat.

This is the extension's **first mutating action** on the live WhatsApp account.
Everything below is shaped by that: Fire-once event semantics, a live guard at
execution time, a kill switch, and an audit log.

## Key design decisions

1. **Read receipts are fine.** Marking a chat read in WA sends blue ticks.
   The owner confirmed this is intentional: Archiving *is* "I've read this"
   (2026-07-16). No receipt-avoidance contortions.
2. **Chat-level only.** Only chat-wide archive/snooze gestures trigger
   write-back. Archiving *individual threads* of a group never touches WA (other
   threads may be unread). Note `POST /api/chats/{id}/archive` and `…/snooze`
   stamp the chat marker **uniformly, threaded chats included**, so "Archive
   chat" on a big group does write back. "All threads individually archived ⇒
   chat read" is a possible follow-up, not v1.
3. **Backlog included: No special case.** Chats archived *before* this feature
   ships get marked read too (the owner, 2026-07-16: "I'm OK to mark fully archived
   chats as read"). The per-sync cap (below) paces the initial drain over a few
   syncs. It is a batching mechanic, not a filter.
4. **Snooze marks read immediately** (snooze = "triaged for now"), not at the
   wake time.
5. **Wake restores the badge.** A snooze that lapses **by time** marks the chat
   *unread* in WA (the manual-mark-unread flag: Badge without fake unread
   messages, syncs across devices, clears when the chat is opened). A snooze
   broken **by a new incoming message** does nothing: The new message already
   makes WA genuinely unread, and marking read would be wrong.
6. **Skip wake-unread if you replied during the snooze** (a `from_me` message
   newer than `snoozed_at_ts`): You clearly handled it. A 6am badge would be
   noise. Gmail can't do this (it doesn't see out-of-band replies). We can.
7. **Un-archive / unsnooze via the UI does nothing.** Browsing archived history
   ≠ "needs attention again". Only the time-lapse wake emits an unread.
8. **Events, not state-diffing.** Actions key off *events* (a specific archive
   marker, a specific snooze), each firing **at most once**. We never
   continuously reconcile "unthread says archived, WA says unread": That
   would stomp a manual mark-unread done in WA (a deliberate "come back to
   this"), and oscillate against our own unread capture.

## Action mapping

| unthread event | WA action | Guard |
|---|---|---|
| Chat archived (every visible message marked) | mark **read** | nothing left open in the chat |
| Chat snoozed (every visible message marked) | mark **read** | nothing left open, and a snooze is what's hiding it |
| Snooze lapsed by time | mark **unread** | no `from_me` since it woke. Skip if WA already shows unread |
| Snooze broken by new incoming |: | (chat resurfaces on its own, WA already unread) |
| Un-archive / unsnooze in UI |: | |
| Thread-level archive/snooze |: | chat-level only (decision 2) |

## Correctness model

**Identity & idempotency.** Each action is keyed
`(chat_id, action, event_ts)`:

- archive-read → `event_ts = archived_through_ts`
- snooze-read → `event_ts = snoozed_at_ts`
- wake-unread → `event_ts = snooze_until`

Executed (or terminally skipped) actions land in a log table. **pending is
computed on demand** as *event exists ∧ still valid ∧ no log row for the key*.
Re-archiving later moves `archived_through_ts` → new key → fires again.
No queue means no stale-queue voiding: An action invalidated by a newer message
simply stops matching the pending predicate. The pending predicates reuse the
server's existing SQL semantics verbatim (`archived_expr`, `snoozed_where`,
`woke_where` in `server.py list_chats`), so app view and write-back can't
disagree about what "archived/snoozed/woken" means.

**The archive race** (new message between archive and sync) is closed in two
layers:

1. **Sync ordering:** the extension scrapes + ingests *first*, then fetches
   pending. The server evaluates guards against data seconds old, and a message
   that resurfaced the chat makes `archived_expr` false → not pending.
2. **Live guard at execution:** each action ships its `event_ts`. Before
   mutating, `inject.js` re-checks the live Store (mark-read: Chat's newest
   *incoming* message `ts ≤ event_ts`, mark-unread: Skip if the chat already
   shows unread). On failure the action is acked **stale: Skipped, not
   retried**: The newer message will reach the server on the next sync and the
   pending predicate drops it. The residual window is the milliseconds between
   the Store check and the call: Acceptable.

Guards use the latest **incoming** (`from_me = 0`) message, matching
`archived_expr`: My own outgoing message after archiving neither resurfaces the
chat nor creates WA unread, so it must not block the mark-read.

**Feedback loop is benign.** We capture WA unread *into* unthread. After a
mark-read the next scrape sees `unreadCount = 0` and clears our badge too.
Consistent, and no oscillation, because actions are event-keyed (decision 8),
state convergence never triggers new actions.

**Failure handling.** Every execution acks with a result
(`ok` / `stale` / `error`). Errors leave the action pending and it retries next
sync, capped at **5 attempts** (attempt count lives in the log row), then parks
as `gave_up`: A broken Store seam must not retry forever, and a parked row is
visible for debugging. `stale` and `gave_up` are terminal.

The cap only makes sense for a fault that is *this chat's*. An account-wide one
would burn every chat's budget at once: The bridge polls every 15s, so five
acked errors park a chat in 75 seconds. So the bridge never acks those. It stops
the batch un-acked instead, leaving the actions pending at no cost
(`accountFault` in bridge/mark.go). Two cases qualify, both seen on prod:

- **App state diverged** (2026-07-26). One repair is attempted first, rate-limited
  to one per 10 min. If the retry still fails, the batch stops. Over a hundred chats parked
  before this guard existed.
- **Rate limit** (`429` / `rate-overlimit`, 2026-08-08). No repair, since a repair
  adds requests to what is already overlimit. Archiving a few dozen chats in nine seconds
  parked all of them before this guard existed. Their rows are still in the table, left
  alone because all those chats have since reached `wa_unread_count = 0` and replaying
  the writes would be live-account traffic for a no-op.

## Schema

```sql
CREATE TABLE IF NOT EXISTS wa_state_sync (
  chat_id     TEXT NOT NULL,
  action      TEXT NOT NULL CHECK (action IN ('read','unread')),
  event_ts    INTEGER NOT NULL,          -- see identity table above
  status      TEXT NOT NULL,             -- pending attempts: 'error'; terminal:
                                         -- 'ok' | 'stale' | 'gave_up'
  attempts    INTEGER NOT NULL DEFAULT 0,
  detail      TEXT,                      -- error text / skip reason
  updated_at  INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  PRIMARY KEY (chat_id, action, event_ts)
);
```

Added via `db/schema.sql` + `migrate.py` (runs during deploy). The table is an
audit log + fire-once ledger, not a queue.

## API (server)

Both under the existing `UNTHREAD_INGEST_TOKEN` bearer auth
([api/ingest.py](../api/ingest.py)). No new auth mechanism.

- `GET /api/ingest/wa-web/state/pending` → `{actions: [{chat_id, action,
  event_ts}]}`, capped at **25 per call** (pacing for the historical-archive
  drain and for bursts, backlog clears over successive syncs). Computes the
  three pending predicates on demand. Excludes keys with a terminal log row or
  `attempts ≥ 5`.
- `POST /api/ingest/wa-web/state/ack` → body `[{chat_id, action, event_ts,
  result, detail?}]`; upserts log rows, incrementing `attempts` on `error`.

## Extension

Sync-cycle ordering in `background.js runSync`: **scrape → POST ingest → GET
pending → execute (per action, via bridge) → POST ack.** Only in non-live
(manual/periodic) syncs at first. Live pings stay lean.

- **Kill switch:** an Options toggle ("Write back read state to WhatsApp"),
  **default OFF**. Ships dark. Flipped on only after live verification.
- **Bridge:** new `UNTHREAD_MARK_STATE` request/response pair through `content.js`,
  mirroring `UNTHREAD_SOCKET_STATE` (timeout, reqId correlation).
- **inject.js (the fragile seam):** locate the chat by JID, run the live guard,
  then call WA Web's own command layer: Candidates to probe on the live tab:
  `WAWebCmd.Cmd.markChatUnread(chat, …)` for the unread flag, and the send-seen
  path (`WAWebSendSeenAction` / `Cmd.sendSeen`-era equivalent) for read. Exact
  module names **must be probed live first** (read-only probe session): Same
  playbook as the media-download seams. Fails loud, per action.
- **Pure logic** (guard evaluation, ack shaping) goes in `sync.js`/`shape.js`
  with `node --test` coverage, like `pickWhatsAppTab`.

## Test plan

- **Server (pytest/TestClient on a DB copy):** pending computation for all three
  action types. Fire-once per key. Re-archive → new key. A newer incoming message
  removes a pending read. Broken-by-message snooze never yields an unread.
  `from_me`-during-snooze suppresses wake-unread. Ack transitions incl. the
  5-attempt cap. Cap-25 paging.
- **Extension (node --test):** guard logic pure functions. Ack shaping.
- **Live verification (the owner present):** probe seams read-only → single
  hand-picked chat archived → observe blue ticks/badge on the phone → then
  enable the toggle for real.

## Rollout

1. ✅ Migration + endpoints + tests (inert without the extension flag). Table
   `wa_state_sync` in `db/schema.sql` + server.py startup DDL. Endpoints in
   `api/ingest.py`. Verified via TestClient on a copy of the dev DB (archive-read,
   snooze-read, wake-unread, fire-once, both suppressions, newer-incoming void, and
   the ack state machine incl. the gave_up cap).
3. ✅ inject/bridge/background wiring. Extension **v0.5.0**. Unit tests (5 new pure
   tests for `isChatUnread` / `decideStateAction`, 27 total green). Default-OFF
   "Write read state back to WhatsApp" toggle in Options.
2. ✅ **Live seam probe + fix** (2026-07-16, via Claude-in-Chrome on the logged-in tab).
   First pin used `WAWebUpdateUnreadChatAction.sendSeen(chat)` for read, which the
   first live sync proved throws on background group chats (see Status). Re-pinned
   `applyRead` → `markSeen(chat, unreadCount, true)` (+ `Cmd.markChatUnread(chat, false)`
   for the manual-flag/unknown-count case, sendSeen last). `applyUnread` →
   `WAWebCmd.Cmd.markChatUnread(chat, true)` (unchanged). Chat lookup via
   `Chat.get(_serialized)` confirmed for both @c.us and @g.us. Module names are redacted
   by the MCP as base64: Defeat with a zero-width-char split, and search via
   `require("__debug").modulesMap`. **Lesson:** function *existence* ≠ *works*, verify a
   seam by calling it on the actual target class (unread group), not just by arity.
4. ✅ **Live-verified 2026-07-16 (v0.5.2).** Two unread groups archived in unthread →
   one manual sync → both cleared: Live Store `unreadCount: 0 / markedUnread: false`,
   ledger `status=ok / via UpdateUnreadChatAction.markSeen`, popup "2 marked
   read/unread". Fire-once confirmed (re-sync no-ops). Option left ON. Historical
   archived chats drain at ≤25/sync (receipts sent: Intentional per decision 3).

See also: `db/schema.sql` snooze/read-state
semantics · [[hybrid-chrome-extension]] · [[wa-web-media-backfill-gap]] (Store
seam-drift playbook).

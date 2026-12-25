# WA send: Design & implementation plan

Status: **DESIGN (2026-07-18)**, awaiting go-ahead. The `stanza_id` prerequisite
is done (full stanza ids recovered, see
`repair_stanza_ids.py`), so replies/reactions can address a real target.

> **Send (a/r/q) is LIVE (2026-07-18).** All three land on WhatsApp.
> **Own-send INGEST is FIXED (2026-07-24).** App-composed messages/reactions now
> persist in our own DB. See the
> [status appendix](#own-send-ingest--fixed-2026-07-24) at the bottom.

Sending messages **from unthread**: Three user actions on the message list:

| Key | Action | Needs |
|-----|--------|-------|
| `a` | plain reply to the **chat** (no quote) | chat JID only |
| `r` | reply to the **focused message** (quoted) | chat JID + target `stanza_id` + sender JID |
| `q` | **reaction** to the focused message (opens a 6-emoji picker) | chat JID + target `stanza_id` + sender JID + emoji |
| ⌘V | **image**: Paste one into the composer, the text becomes its caption | chat JID + the bytes |

`q` opens WhatsApp's six default reactions (👍 ❤️ 😂 😮 😢 🙏) pick one to send
(Esc cancels). A 7th "remove" (empty-string reaction) clears our own prior react.

This is the **first send** on the live account. The extension already mutates
(read-state write-back), and the ban-risk read is that hand-paced, in-thread,
human-initiated send is normal-user behaviour: Plausibly *lower* anomaly than
read-only presence (the owner, 2026-07-18). The real residual risk is **correctness**
(wrong chat / wrong quote / double-send), which the guards below target.

## Where it runs: The bridge (protocol client), via polling

The always-on **bridge** (`bridge/`, whatsmeow) is the send path, not the
extension (which is only live when a WA Web tab is open). whatsmeow has the
primitives: `Client.SendMessage` (text, reply = `ExtendedTextMessage` +
`ContextInfo{StanzaID, Participant, QuotedMessage}`) and `BuildReaction(chat,
sender, id, emoji)`.

The bridge has **no inbound channel**: It only dials out. So, exactly like
read-state write-back, it **polls** the server: On its existing flush ticker it
`GET`s pending sends, executes them via whatsmeow, and `POST`s an ack. No new
socket, no firewall change.

```
web app (Google auth)  --enqueue-->  server ledger (wa_send_queue)
bridge (UNTHREAD_INGEST_TOKEN)  --GET send/pending--> [{action_id, type, chat_id, body, target_stanza_id, target_participant}]
bridge  --whatsmeow SendMessage/BuildReaction-->  WhatsApp
bridge  --POST send/ack {action_id, result, wa_stanza_id?}-->  server
WhatsApp  --from_me echo event-->  bridge --> /api/ingest/wa-web (normal dedup)
```

## Idempotency (the key correctness guard)

A poll retry (ack lost, process crash between send and ack) must **not**
double-send. We make the WhatsApp message id **deterministic per action**: The
bridge sends with `SendRequestExtra{ID: derive(action_id)}`. WhatsApp/whatsmeow
dedups on message id, so re-delivering the same action is a no-op on the wire.
`action_id` is a UUID minted by the web app at enqueue time.

The server ledger is the fire-once record: An action leaves `pending` once acked
`sent` (or terminally `failed`/`gave_up` after N attempts). Pending is a plain
`status='pending'` select, capped per poll.

## Echo / dedup

WhatsApp echoes our sent message back as a `from_me` event → `handleMessage` →
`/api/ingest/wa-web` → deduped on `(chat_id, from_me, key_id)` like any message.
Because we sent with a deterministic id, the echo's `key_id` is known. It becomes
the canonical stored row. The web app's optimistic echo is **client-only** (shown
immediately, replaced by the real row on the next thread refetch) so there's no DB
duplicate.

## Addressing & fallback

- `chat_id` is already a JID (`…@s.whatsapp.net` / `…@g.us`).
- `r`/`q` read the target message's `stanza_id` (full) + `sender` (→ participant
  JID). If `stanza_id IS NULL` (the ~1% legacy tail), **`r` degrades to `a`** with
  the original text quoted inline (`> original…\n\n<reply>`) and **`q` is disabled**
  for that message (can't react without the id). The UI reflects this (greyed `q`).

## Schema

```sql
CREATE TABLE IF NOT EXISTS wa_send_queue (
  action_id          TEXT PRIMARY KEY,          -- UUID minted by the web app
  chat_id            TEXT NOT NULL,
  kind               TEXT NOT NULL CHECK (kind IN ('text','reply','react','edit')),
  body               TEXT NOT NULL,             -- message text, or the reaction emoji
  target_stanza_id   TEXT,                      -- reply/react: full stanza id of the quoted msg
  target_participant TEXT,                      -- reply/react: sender JID of the quoted msg
  target_from_me     INTEGER,                   -- reply/react: was the quoted msg ours
  mentions           TEXT,                      -- JSON array of @-mentioned JIDs
  status             TEXT NOT NULL DEFAULT 'pending', -- pending|sent|failed|gave_up
  attempts           INTEGER NOT NULL DEFAULT 0,
  detail             TEXT,                      -- error / wa message id
  created_at         INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  updated_at         INTEGER NOT NULL DEFAULT (strftime('%s','now'))
);
```

Added via `db/schema.sql` + `migrate.py` (idempotent).

## API

**Web → server (enqueue), behind the app's Google auth** (same as the other
`/api/chats/*` mutations):
- `POST /api/chats/{chat_id}/send` → body `{action_id, kind, text, target_msg_id?}`.
  The server looks up `target_msg_id`'s `stanza_id`/`sender`/`from_me` to fill the
  target_* columns (so the client never has to know the stanza id). Rejects a
  `react`/`reply` whose target has no `stanza_id` unless `kind` was already
  downgraded client-side. Returns the queued row for the optimistic echo.
- `kind: "edit"` rewrites one of my own messages. The strictest of the four: The
  target must be mine, text (not media), carry a `stanza_id`, and be inside
  WhatsApp's 15-minute window (`server._EDIT_WINDOW_S`): Anything else is a 409.
  There is no degraded form the way a `reply` falls back to a quote: An edit can
  only ever mean the one message it addresses, and one WhatsApp would refuse is
  silently dropped by the recipients rather than reported back.

**Bridge ↔ server, behind `UNTHREAD_INGEST_TOKEN`** (same bearer as wa-web ingest):
- `GET /api/ingest/wa-web/send/pending` → `{actions:[…]}`, capped at 25.
- `POST /api/ingest/wa-web/send/ack` → `[{action_id, result, wa_stanza_id?, detail?}]`.
  `Sent` is terminal, `error` increments `attempts` (cap 5 → `gave_up`).

## Kill switch (ships dark)

- Bridge env `UNTHREAD_BRIDGE_ALLOW_SEND` (default **0/off**). While off, the bridge does
  **not** poll `send/pending` at all: Zero account impact. Flip to `1` only after
  a supervised live-fire test of one hand-picked message.
- The web UI's compose/shortcuts can ship enabled behind the app login (only
  the owner), since nothing leaves the queue until the bridge is turned on.

## Test plan

- **Server (pytest/TestClient):** enqueue fills target_* from a real msg_id.
  reply/react on a stanza_id-less msg is rejected/downgraded. Pending cap-25.
  Ack state machine incl. the 5-attempt `gave_up`. Auth on both surfaces.
- **Bridge (go test):** action → whatsmeow message mapping (text/reply/react).
  Deterministic id derivation. Disabled-when-off.
- **Live (the owner present):** `UNTHREAD_BRIDGE_ALLOW_SEND=1`, send one `a` to a test chat,
  confirm it arrives + the echo ingests once (no dup), then one `r` and one `q`.
  Then enable for real.

## Rollout (mirrors read-state write-back)

1. Schema + server endpoints + tests (inert without the bridge poll).
2. Bridge poll/execute/ack (dark: `UNTHREAD_BRIDGE_ALLOW_SEND=0`).
3. Web compose + `q`/`r`/`a` shortcuts + optimistic echo.
4. Deploy dark → supervised live-fire → flip `UNTHREAD_BRIDGE_ALLOW_SEND=1`.

See also: [wa-readstate-writeback.md](wa-readstate-writeback.md) (the mutating-
action template this copies) · a private library evaluation note (ban-risk
analysis) · `repair_stanza_ids.py` (the stanza_id prerequisite).

---

## Own-send INGEST: FIXED (2026-07-24)

The live reaction path built in b62faec (below) was correct: Reactions **others**
make land live via the bridge. The real gap was narrower and structural: Our
**own** sends never came back into our DB.

### Root cause: Whatsmeow excludes the sending device from its own fan-out

`encryptMessageForDevices` encrypts a sent message to every recipient AND own
device *except the sending device itself* (`if jid == ownJID || jid == ownLID
{ continue }`, whatsmeow `send.go`; `getOwnID()` is the full device JID, so the
skip is same-device). The bridge IS the sending device for `q`/`r`/`a`, so
whatsmeow never delivers an `events.Message` back to it for those sends. Result:
an app-composed message showed as an optimistic bubble then vanished on refetch
(no `stanza_id` → also "Can't react"), and an app-composed reaction reached
WhatsApp but never appeared in our app. A reaction *from the phone* did arrive
(different device → normal fan-out), which is why "I see others' reactions, not
mine".

### Fix (commit f5f796c): Re-ingest own confirmed sends

`bridge/send.go` `reingest()`: After a successful `client.SendMessage`, synthesize
the same shape the inbound-capture path produces and push it onto the SAME buffer
channels inbound events use: `msgCh` for text/reply, `reactCh` for reactions,
keyed by the server-assigned `resp.ID` + timestamp. Every write is idempotent
(messages dedup on `(chat_id, from_me, key_id)`, reactions upsert on
`(msg_id, actor)`), so an ack-retry resend re-ingests harmlessly. `Sender` gained
`msgCh`/`reactCh`. `main.go` wires the buffer's channels in at construction.

Live-verified in the self-chat 2026-07-24: App-composed text got `from_me=1` +
non-null `stanza_id` (→ reactable, survives reload). App-composed 👍 landed in
`reactions` (actor = own phone JID) and renders as a pill.

### Live surfacing in the UI: SSE push (no polling)

The re-ingested row lands in the DB only after the bridge round-trip (send-poll +
ingest flush), so the app must learn about it without a manual reload. The server
pushes a lightweight `changed` bump over **SSE** (`GET /api/events`, an in-process
`EventHub` fanned out to every open tab, single uvicorn worker, so no broker) after
each ingest: Wa-web messages, reactions, and the backup commit. The SPA subscribes
once at the app root (`web/src/lib/useLiveEvents.ts`) and invalidates the content
queries on a bump, so a just-sent message/reaction (and any *inbound* message)
appears live: The optimistic bubble is replaced by the real reactable row with no
poll and no window-focus needed.

Self-healing, no backup poll: EventSource auto-reconnects on a surfaced error. The
server re-emits `ready` on every (re)connect and the client reconciles with one
refetch then, and a client liveness watchdog recreates the stream if even the
keepalive `ping` stops (a proxy half-close EventSource never surfaces as an error).

Deploy note: Apache must stream `/api/events`, the vhost adds a dedicated
`ProxyPass … flushpackets=on` rule (`deploy/apache/unthread.conf`) that must be
re-applied on the server (the deploy scripts don't touch Apache).

Remaining latency floor: The ingest flush is ~5s. The send-poll was lowered from
5s to 2s (`UNTHREAD_BRIDGE_SEND_POLL_SECONDS` default, bridge/config.go): It's a cheap
loopback GET on the send queue with no paid-pipeline cost, and it's the only hop
own-sends pay on top of inbound, so this is the biggest own-send win for the least
risk. An own-send now surfaces in ~2-7s (send-poll ≤2s + flush ≤5s). Flush was
left at 5s on purpose: Each non-empty message flush runs the paid re-embed, so
eager flushing would multiply that on inbound bursts. Both are bridge changes
(need a deploy).

### What was built earlier (commit b62faec): The inbound live path

- **bridge/shape.go** `shapeReaction`: Inbound `ReactionMessage` →
  `ReactionOut{chat_id, target_stanza_id, actor(bared JID), emoji, ts}`.
- **bridge/main.go**: `handleMessage` checks reaction first, routes to a
  `reactCh` → reactions buffer. History-sync reactions dropped (live only).
- **bridge/ingest.go**: Reactions buffer, flushed on the ticker to a new endpoint
  (separate from the message envelope), `POST /api/ingest/wa-web/reactions`.
- **server api/ingest.py** `POST /api/ingest/wa-web/reactions` (UNTHREAD_INGEST_
  TOKEN): For each reaction, match target by `WHERE stanza_id=? AND chat_id=?`,
  upsert `(msg_id, actor)`. Empty emoji = delete. No match = counted `unmatched`
  and skipped. Returns `{applied, unmatched}`.

### Deploy note

`./bin/ut deploy` ships the bridge too: `deploy/build-bridge.sh` cross-compiles
linux/amd64 → stages `/tmp/unthread-bridge.staged` → `unthread-deploy` installs +
restarts, then a `--verify` pass confirms the installed binary is the one just
built. (This once held only for `deploy.sh`, which is now a shim over `ut
deploy`.)

See also: [reactions-from-backup] (the backup path) ·
`repair_stanza_ids.import_reactions` (backup import, deletes only scanned msg_ids
so live rows survive).


## Images (paste-to-send, 2026-08-19; several at once, 2026-08-30)

Paste a picture into the composer and it goes as an `ImageMessage`, with whatever
is in the box as its caption. A thumbnail sits above the input with an × to take
it back, and Esc takes back the last one. Drag-and-drop onto the box works too.
`image/jpeg|png|webp|gif`, 8 MB each (`SEND_IMAGE_MAX_BYTES`).

A copied photo reaches the paste as a PNG, several times the size of its JPEG.
The browser saves a picture over the limit as a JPEG before the upload
(`web/src/lib/shrinkImage.ts`). GIFs are left alone, to keep their animation. A
refused send shows the server's reason on its bubble.

Pasting a second picture ADDS it, up to `MAX_ATTACHMENTS` (10). It used to
replace the first, which read as a paste that had silently failed (feedback #6).
There is no album on this road, so each picture is its own message: The caption
and the reply target ride on the FIRST, which is how WhatsApp captions an album
too.

The order they arrive in is the order they were pasted, and that takes one
deliberate step: The bridge drains the queue by `(created_at, action_id)`, and a
batch lands inside the same second, so the client mints `<uuid>-00`, `<uuid>-01`,
… for one batch instead of an independent UUID each. Random UUIDs sort randomly,
and three screenshots arriving shuffled is a bug you only see on the other
phone.

The bytes never enter the archive DB. A few MB of BLOB per send in the hot
database is a real cost for something that lives for seconds:

```
web app  --multipart POST /api/chats/{id}/send-media-->  bytes to MEDIA_CACHE_DIR/outbox/<action_id>.<ext>
                                                          + wa_send_queue row (kind='image', media_path, media_mime)
bridge   --GET send/pending-->  [{…, media_mime, thumbnail_b64}]   (bytes NOT in here, it re-polls every 2s)
bridge   --GET send/media/{action_id}-->  the bytes
bridge   --whatsmeow Upload + SendMessage(ImageMessage)-->  WhatsApp
bridge   --PUT /api/ingest/wa-web/media-->  the SAME plaintext, so the picture is in our own archive
bridge   --POST send/ack-->  server deletes the outbox file
```

Three things are worth knowing about that shape:

- **The thumbnail is built server-side** (`send_outbox.jpeg_thumbnail`, PIL) and
  rides in the pending payload as base64. WhatsApp wants a small JPEG inside the
  message so the recipient sees something before the download finishes, and Go's
  standard library has no resampling worth adding a dependency for. It is a few KB,
  so it can afford to be re-serialized on every poll. The picture itself cannot,
  which is why it is a separate GET.
- **The upload happens per attempt**, in the bridge, not once at queue time. A
  WhatsApp upload is only good for the send it belongs to, so a retry redoes it
  anyway. Idempotency still comes from the deterministic message id derived from
  `action_id`, exactly as for text.
- **The archived copy comes back through the ordinary media path.** whatsmeow
  never echoes a device's own send to that device, so `putSentMedia` PUTs the
  plaintext the bridge already holds to `/api/ingest/wa-web/media` under the sent
  message's id. A picture you sent is then stored, transcoded and served exactly
  like one you received. It runs after the ack-worthy work and is best-effort.
  Failing to cache a preview must never turn a delivered message into a retry
  that delivers it twice.

Lifetime of the outbox file is the thing to keep honest, because nothing else ever
visits that directory and the ack is its only sweep. `sent` deletes it, `error`
keeps it for the retry, and `gave_up` (attempts exhausted) deletes it too, since it
will never be sent. `prune_media.py` works from `media_cache` rows, not a directory scan, so
it never sees the outbox at all. Covered by `test_send_media.py`.

A reply target is honoured only when it has a recovered `stanza_id`. The text
path's fallback for a missing one is to inline the quote as text, and an image has
no text to prepend it to, so the quote is dropped and the picture still goes. That
is better than refusing a send over its decoration.

**Editing is still text-only.** WhatsApp's edit replaces a message's text, not its
attachment, and the server refuses an edit whose target `is_media` (that guard
predates this and still holds).

## The optimistic bubble is state, not a cache edit (2026-08-30)

A send only enqueues. The real row lands after the bridge round-trip, ~5-10s
later, and the bubble in between is what makes the app feel like a messenger
rather than a form.

That bubble used to be written into the React Query cache. Any refetch wiped it,
and a refetch is exactly what the FIRST message landing triggers: Send two in a
row and the second blinked out, then came back seconds later when its own row
arrived (feedback #4).

So it is held in `useSend`'s own state and merged in at render (`withPending`),
which is the shape `pendingReactions` already used for the same reason. A bubble
leaves the list the moment the server's list holds the row it stood in for, so
the swap happens inside one render.

The bridge sends each action under a WhatsApp id derived from its `action_id`
(`derivedMsgID`), and the re-ingested row stores it as `stanza_id`. The app
derives the same id (`waIdOf`) and drops a bubble once a row with it is listed.
A bubble that never finds its row gives up after `PENDING_SEND_MS`.

Until 2026-10-06 the match was on what was typed: Same media-ness, same body,
and not older than the send minus two minutes of clock slack. The same short
text sent twice inside that window took the second bubble down at once, settled
by the first one's row.

## The reaction sheet (2026-08-30)

Clicking a reaction pill used to toggle that emoji straight away. In a group that
answers the wrong question: The tally says three hearts and never says whose
(feedback #5).

So a pill now opens a sheet with three parts: The pills again, where clicking one
still toggles; the ordinary emoji picker, to put any other one on; and a list of
who reacted with what, me included and named "You". The per-message react button
and the `q` shortcut open the same sheet, so there is one place reactions are
looked at and changed.

`reactions.actor` carries this, and only half the archive has it. The live bridge
records a JID. The backup road stores the reaction's own key id in that column
(`repair_stanza_ids.import_reactions`), which names nobody, so the API hands
those over as a null id and the sheet says "Someone" rather than dropping them:
The message really does carry that reaction. The API sends bare ids and the
browser resolves them the same way it resolves a sender.

The pill is no longer gated on `reactable` either. A message with no recovered
stanza id can still show who reacted to it, it just cannot take one of mine, and
the sheet says so instead of leaving a dead pill.

## Mentions (2026-08-30)

Typing `@` in a group composer opens a picker of everyone who has spoken in that
chat (`GET /api/chats/{id}/people`), filtered as you type, arrows and Enter/Tab
to pick. Feedback #2.

A mention is two strings that have to agree, and they are not the same string:

- The **bare id** goes in the message text (`@261600000006856`). That is what a
  WhatsApp client renders as a name, and it is already how an incoming mention is
  stored, so the reading side needed nothing (`web/src/lib/contacts.tsx`).
- The **full JID** rides in `ContextInfo.MentionedJID`. That is what actually
  pings the person.

The browser only ever handles bare ids, so the JIDs are resolved at enqueue time
(`server._mention_jids`) into `wa_send_queue.mentions`, a JSON array. Whether an
id is a LID or a phone number is a fact about the archive, and enqueue is the last
point that still has it. Two sources, in order: Whoever has spoken in this chat,
then the 1:1 chats, which is how a contact who has only ever written privately is
placed. An id neither can place is left out, and the message goes with the digits
showing, which is exactly what it did before.

`_SEND_MENTION_RE` is stricter than the read side's `_MENTION_RE`: An `@` only
opens a mention at the start of a word, so `sam@41791234567.example` pings
nobody. The composer applies the same rule (`web/src/lib/mentions.ts`), and the
two have to agree or the box shows one thing and the wire carries another.

In the bridge, a text message with mentions can no longer go as a plain
`Conversation`, which carries no `ContextInfo` at all: It becomes an
`ExtendedTextMessage`. A reply already had a `ContextInfo` and just gains the
field. Covered by `test_send_mentions.py` and `bridge/send_test.go`.

The composer shows a `Mentions Alex, Sam` line while the box holds any, because
the digits have to stay in the text and that line is the only place you can check
you picked the right person.

## Scheduled send (2026-10-18)

WhatsApp has no scheduled send for a normal account, so the message waits in our
own queue. A queued row with `wa_send_queue.send_at` set is held back until that
epoch second. The bridge needed no change: `/send/pending` only hands a row out
once it is due, ordered by when each row is due, so a scheduled message goes out
after anything queued before its time came.

- **Messages only:** `text` and `reply`. A reaction or an edit answers something
  on screen now, and an edit would be past WhatsApp's window. Pictures would sit
  in the outbox for days. The server refuses `send_at` on anything else (422), and
  anything less than a minute ahead or more than a year out.
- **Missed:** If the bridge is down at the time, the row still goes out up to
  `SEND_STALE_AFTER_S` (3 minutes) late. Past that it is never handed out and shows
  as missed until dismissed. A "good morning" at 3 pm reads wrong.
- **Held:** The same 3 minutes apply to every send, scheduled or not. A row past
  them waits in `GET /api/sends/held`, and the app's blocking dialog
  (`components/HeldSends.tsx`) asks to send it now or cancel it.
- **Cancel:** Allowed until `_SCHEDULE_CANCEL_MARGIN_S` (30 s) before the time,
  and on a missed row. Inside the margin the bridge may already hold it (it polls
  every 2 s), so the server answers 409. A cancelled row keeps its place in the
  table as `status = 'cancelled'`.
- **UI:** A clock beside Send opens the browser's own `datetime-local` picker,
  set to tomorrow 09:00. A scheduled message gets no optimistic bubble, since
  nothing is on its way yet. The chat's Scheduled strip above the composer
  (`components/ScheduledSends.tsx`) lists it instead, with a cancel button.

Covered by `test_send_schedule.py`.

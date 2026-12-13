# Clearing notifications across devices

Status: **Shipped.** Raised as app feedback #1 (2026-08-27): "When a chat gets
viewed or even archived on another device, can we clear any related
notifications on all other devices?"

## The one fact that shapes everything

A notification belongs to the device that drew it. There is no cross-device
notification API. Nothing on the desktop can reach the phone's lock screen, so
every device has to be told separately, and each device closes its own.

The closing itself is easy, and is the same everywhere: The service worker owns
every notification it drew, so `registration.getNotifications()` finds them and
`.close()` removes them. All the work is in getting that to run on the right
devices, at the right time, on the right notifications.

## Two roads, one rule

- **In-page** (`web/src/lib/useNotify.ts`). Needs a page that is executing. Runs
  off the SSE bump, and draws through the worker where there is one.
- **Web push** (`server.push_new` to `web/public/sw.js`). Needs no page. The
  only road that reaches a suspended phone.

Both build the same notifications and tag them identically, so the same message
can only ever hold one slot on screen. `server._push_items` and `useNotify.plan`
are the two implementations of that one rule, and they must agree on tags.

## Grouping: Per chat, not globally

Both roads show one notification per message up to 3 (`MAX_INDIVIDUAL`,
`_PUSH_MAX_INDIVIDUAL`). Past that the chat collapses to a single line for
itself, titled with the chat name, bodied "K new messages", tagged
`ut-chat-<chat_id>`, and linked to its own newest message.

Per chat rather than globally, which is what the collapse used to be:

- **Deep links survive it.** A summary that spans chats can only point at
  `/chats`. A per-chat one lands on the newest message in that chat, through the
  same `messageHref`/`_push_href` every other list uses.
- **Peeking survives it.** The threshold bites per chat, so three messages in
  one chat still show their text. Four messages across four chats used to
  collapse into a count you could read none of.
- **It is matchable.** The notification carries a `chat_id`, so the cleanup
  below can decide whether it has been dealt with. The old global summary never
  could, which is the real reason it had to go.
- **It is bounded by conversations, not messages,** which is how every native
  messaging client does this.

Past `MAX_CHATS` (3) even those collapse into the one global line, on
`ut-many`. `_NOTIFY_MAX` is 20, so a quiet hour followed by a burst could
otherwise stack 20 notifications where there used to be one.

## What counts as dealt with

`_notify_rows`, unchanged. Not a second answer to the same question: A
notification cleared on a rule the feed disagrees with is a notification that
vanishes for something still sitting in the list. That is the trap
`triage_sql.py` exists to close, and it applies here word for word.

So the cleanup is a recompute, not a diff. `server._clear_set` runs the ordinary
notification query over a fixed lookback and ships the result:

```json
{"since": 1756300000, "msg_ids": [...], "chat_ids": [...]}
```

`web/public/sw.js` `clearStale` judges each notification on screen by its shape:
A per-message one lives while its `msg_id` is listed, a per-chat one while its
chat has anything left, the global one while anything at all does.

**The window is a guard, not an optimisation.** Beyond `_CLEAR_WINDOW_S` (3
days) the recompute cannot tell "dealt with" from "before my time", so a
notification older than `since` is left alone rather than guessed at. A list cut
at `_CLEAR_MAX` moves `since` up to what it still covers.

A cleanup-only push uses `_REDRAW_WINDOW_S` (12h) instead. Its worker may redraw
or draw the fallback, and both are bounded by `since` (see below). The window was
12h everywhere until 2026-10-06, which left 15 of the 19 notifications one Chrome
held unclearable.

Only archive and snooze clear (`MSG_HIDDEN`). Viewing is not enough, so
WhatsApp-native read stays out (the owner, 2026-08-27).

## How it travels

`_publish_triage` runs at the end of each of the four triage writes and
announces the gesture on both roads.

**SSE, to the pages that are running.** A `triage` bump naming the chats.
`useLiveEvents` now reads the event type and routes it: `changed` still
polls for new notifications, `triage` runs `useNotifyClear`, which fetches
`/api/notifications/clear` and relays it to the worker. The page cannot close
these itself, because they belong to the worker.

Worth having on its own, independent of notifications: A second open tab sat
stale after an archive until the next ingest.

**Push, to the phone that is suspended.** `push_triage` sends the same set with
no new items. Only for gestures that HIDE something. Un-archiving moves the
other way, and must never draw a notification for something you just reopened.

## Satisfying iOS without buzzing

`userVisibleOnly: true` is required and enforced. A push whose handler shows
nothing makes Safari draw its own generic "updated in the background" line,
which is worse than the stale notification, and repeat offenses can cost the
subscription. So a clear-only push is never legal.

The worker resolves this with what it already has: After clearing, it re-shows
one **surviving** notification, verbatim, on its **unchanged tag**. A new tag
draws a new notification and alerts. An existing tag replaces in place, and
neither road sets `renotify` (it defaults to false), so the replace is silent.
Re-showing a survivor therefore satisfies `userVisibleOnly` without interrupting
anyone.

Any change that redraws a survivor under a DIFFERENT tag turns every cleanup
into a buzz. This is the sharpest edge in the feature.

The worker picks the survivor rather than the server, because only the worker
can see what is actually on screen. A server-chosen item might carry a tag that
device never received, which is exactly the buzz above.

### The zombie: Which survivor, and how old (2026-08-30)

"Silent" is a phone fact. On a phone the notification is still on the lock
screen, so the same tag replaces it in place. On a desktop the banner is gone
seconds after it appeared and only the notification centre still holds it, so
the same call draws a FRESH banner.

That is what feedback #3 was: A desktop notification for a message from two days
earlier, announced out of nowhere because something unrelated had been archived
on the phone.

Two guards, both in `sw.js` `redrawable`:

- **Newest, not last.** `getNotifications()` promises no order, so taking the
  last of them can hand back the oldest thing on the device.
- **Inside `clear.since` only.** A notification older than the window survives
  `clearStale` because the server cannot tell "dealt with" from "before my
  time". That is a reason to LEAVE it alone, and none at all to redraw it.

With nothing inside the window to re-show, the push falls through to `fallback`,
which `_clear_set` already bounds to the same 12 hours (`_REDRAW_WINDOW_S`). So
the oldest thing a cleanup can now put on screen is twelve hours old, and it is
something still genuinely open.

Two fallbacks behind that:

- **Nothing open at all.** No survivor is possible, so `push_triage` sends
  nothing (the owner, 2026-08-27). Those notifications clear the moment the app is
  next opened, on the live-page path. That is the least harmful case: You open
  the app, it is empty, and they go.
- **Something open, but this device is showing none of it.** Rare. The payload
  carries one `fallback` item, and the alert it costs is for a message that is
  genuinely still unread.

### Chromium needs none of this (2026-09-23)

"Rare" was wrong. A desktop Chrome that clicked or dismissed its notifications
holds nothing, so EVERY archive there drew `fallback` as a fresh banner: 10 in
3.5 days on one laptop. Feedback #13 and #14 are two of them, each caught in
`push_log` about 30 seconds before the note was filed. The banner was the
newest open message, hours after it first rang.

And on Chromium the redraw bought nothing. Its rule
(`push_messaging_notification_manager.cc`) is looser than Safari's:

- Any notification of ours still on screen satisfies the push, whenever it was
  drawn.
- A visible app tab exempts the push outright.
- Otherwise a silent push spends budget: 2 points each, up to 12 a day for an
  engaged site. Only an empty budget brings the generic line.

So `sw.js` draws nothing on a clear-only push when its endpoint is a Chromium
push service (FCM, WNS), and logs `why: "quiet"`. The redraw and `fallback`
stay for every other service, Safari's first among them.

## Things that needed no code

**Not pushing the device that did the archiving.** It has a focused window, and
the worker already draws nothing while one is focused. No per-client id, no
endpoint riding along on the mutation.

**Coalescing.** Archiving a chat marks every message in it, and "archive all"
would fan out one push per chat. `_PUSH_COALESCE_S` (3.0s) and the
`_triage_pending` guard already fold that into one send.

## Reading what actually happened

The fix above did not hold: Three more reports of a days-old reaction announcing
itself came in (app feedback #6, #8, #10), the last of them on 2026-09-16, with
the guards live on prod since 2026-09-08. The server's own tables ruled out its
half. The reaction sat three days behind every device watermark and outside the
12-hour clear window, so no fan-out could carry it.

That left the service worker, which decides every redraw and had no output at
all. `push_log` (db/schema.sql) is the fix for that, and only that: It records
nothing new, it just writes down what both ends already did.

    ut push-log 40

Each send writes a `server` row (which device, which item tags, the watermark it
queried from, the clear window it sent). Each device then writes a `worker` row
for the same push: What it was HOLDING before anything closed, with each
notification's own timestamp, what `clearStale` closed, what survived, which
branch ran (`why`: items / quiet / redraw / fallback / focused / nothing) and
what it drew. Clicks and the in-page relay report too.

Read them as pairs. Three shapes say what is wrong on their own:

- A `worker` row with no `server` row before it: The device announced something
  nobody sent.
- `why: "redraw"` or `"fallback"` with a `drew` tag whose `held` entry is days
  old: The guards are not holding.
- `drew` matching `sent` on a push whose `held` already contained that tag: The
  same message being re-announced rather than replaced.

Only sends are logged. A fan-out that found nothing new drew nothing anywhere,
and the ingest path calls `push_new` every few seconds while the bridge is busy.

## What this is not

Not a read-state sync. Nothing here writes to WhatsApp, and it shares no path
with `wa_state_sync`. It only decides which notifications a device still has a
reason to display. See [wa-readstate-writeback.md](wa-readstate-writeback.md)
for the write-back, which is a different problem in the other direction.

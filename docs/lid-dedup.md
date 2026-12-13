# LID vs phone-JID duplicate chats

Status (2026-07-23): **forward-prevention LIVE** (bridge `resolveChatPN`) **and
reconciliation RAN on prod.** `merge_lid_chats.py` is wired into `analyze.sh` as an
idempotent janitor (under the pre-run snapshot). First prod run merged about a quarter of the
`@lid` chats into their PN chats (moved a handful of messages, dropped hundreds that the iOS backup
had already captured under the PN id: The `@lid` copies were fully redundant),
backfilling the surviving PN rows' full `stanza_id`/`sender_jid`. Message and chat
totals dropped, zero orphaned rows. The other `@lid` chats have no PN
chat yet (`PN chat absent`), so they're left as-is. Each auto-consolidates on a
later `ut analyze` once a PN chat appears (the forward-fix creates one on the
contact's next message). Verified on a synthetic DB (13/13) + on prod via `ut sql`.

## The problem

WhatsApp addresses the same 1:1 conversation two ways: By phone number
(`<n>@s.whatsapp.net`, "PN") or by a hidden LID (`<n>@lid`), depending on context.
The bridge used the chat JID as it arrived, so one contact splits into two chats:

| chat_id | source | span | msgs |
|---|---|---|---|
| `41780000093@s.whatsapp.net` | phone backup + some live | 2015 → now | 100k+ |
| `66900000002994@lid` | live bridge only | 2026-07-18 → now | hundreds |

(Another pair: `4915100000023@s.whatsapp.net` ↔ `244600000008798@lid`.) The `@lid` chat holds only recent live messages and is missing the
backup history + media, so it looks like a broken duplicate.

## Forward-prevention (built, commit baf8ce8: Bridge, ships dark)

`bridge/main.go resolveChatPN`: Before shaping a live message, if `info.Chat` is a
`@lid` 1:1, resolve it to the phone JID via whatsmeow's `Store.LIDs.GetPNForLID`
and rewrite `info.Chat`. Live messages then land on the same chat as the backup.
Falls back to the LID untouched if the mapping isn't known yet (no regression).
Groups (`@g.us`) are never rewritten.

**Needs a bridge redeploy** to take effect (cross-compile + stage, see
[wa-send.md](wa-send.md): `ut deploy` does NOT rebuild the Go bridge). After
deploy, confirm a new message to a known-LID contact lands on the `@s.whatsapp.net`
chat, not a fresh `@lid` one.

## Reconciliation of the EXISTING split chats (BUILT: `merge_lid_chats.py`)

Merges the already-captured `@lid` chats into their PN chats. It **mutates the
durable archive** (moves messages, deletes chat rows), so it runs under
`analyze.sh`'s pre-run snapshot (`backup_db.sh`). Restore = `cp` the snapshot back.

**Mapping source.** The bridge's whatsmeow session DB
(`/var/lib/unthread/bridge/unthread-bridge-session.db`) has `whatsmeow_lid_map(lid, pn)`
- the authoritative LID↔PN map (bare user-parts), populated as the bridge learns
contacts. The script reads it (read-only) to map each `<lid>@lid` chat to
`<pn>@s.whatsapp.net`.

**What it does** (`merge_lid_chats.py`, idempotent, best-effort):
1. Load `{lid: pn}` from the session DB. Missing/unreadable (e.g. on the Mac) ⇒
   skip, exit 0.
2. For each `chat_id LIKE '%@lid'`: Resolve target `<pn>@s.whatsapp.net`. Skip if
   no mapping or the target chat doesn't exist (left as-is).
3. Per lid message: If the PN chat already has the same message under ingest's
   exact dedup identity `(from_me, substr(key_id,1,17))`, backfill the surviving PN
   row's full `stanza_id`/`sender_jid` from the lid row, then drop the lid
   duplicate (+ its reactions, `media_cache`/`saved_messages` cascade). Otherwise
   re-key it to the target (`UPDATE chat_id`): Never deleted.
4. Re-point any `threads`/`topics` (defensive, out-of-scope 1:1s have none), delete
   the lid chat's stale `wa_state_sync`/`wa_send_queue` rows, then delete the
   emptied lid `chats` row. (Triage came with the messages: `message_triage` is
   keyed by `msg_id`, so re-keying a message carries its marks along.)

**Runs where.** Wired into `analyze.sh` (after ingest/contacts, before
scope/thread, so moved messages thread under the PN chat). So `ut analyze` on the
VPS snapshots first, then reconciles. It is a no-op on re-runs (no `@lid` chat with
a mapping + existing PN target left), which also makes it a standing janitor for
any future stray `@lid` chat the forward-fix missed.

**Verify (prod, after `ut analyze`):** `ut sql` before/after,
`SELECT COUNT(*) FROM chats WHERE chat_id LIKE '%@lid'` drops to 0 (for mapped
chats). The PN chats' message counts rise by the moved count. Total messages
unchanged minus deduped. Tested on a synthetic DB (`scratchpad/test_merge_lid.py`,
13/13).

See also: [wa-send.md](wa-send.md) (bridge deploy mechanics), the
`repair_stanza_ids.py` reconcile pattern (backup-side stanza recovery).

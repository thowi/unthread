-- unthread.db: Canonical normalized store for WhatsApp history AND the live
-- feed.
--
-- Two sources write here (messages.source records which):
--   'wa-web'  the bridge: A linked WhatsApp device streaming messages, unread,
--             receipts, reactions and group metadata within a flush interval.
--             This is the CURRENT state of every chat, seconds old.
--   'ios'     the periodic iPhone backup, via whatsapp-chat-exporter's per-chat
--             JSON. Deep history and media bytes, i.e. what predates the bridge
--             or what the bridge only saw as metadata.
-- The two dedup onto the same rows (chat_id, from_me, key_id), so a chat reads
-- as one continuous history no matter which side captured a given message.
--
-- Designed to be UPSERT-ONLY (never DELETE message rows) so the DB preserves
-- messages that are later deleted on the phone: i.e. this DB, not the Drive
-- JSON, is the durable archive. msg_id was verified globally unique across all
-- chats (164,816 messages / 562 chats), so it is the natural primary key and
-- makes re-ingests idempotent.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- raw layer --

CREATE TABLE IF NOT EXISTS chats (
  chat_id        TEXT PRIMARY KEY,     -- e.g. 49...-...@g.us  or  41...@s.whatsapp.net
  name           TEXT,
  chat_type      TEXT,                 -- JSON "type": individual | group
  status         TEXT,
  media_base     TEXT,
  first_seen     TEXT DEFAULT (datetime('now')),
  last_ingest    TEXT,
  n_participants INTEGER,              -- distinct-speaker proxy (COUNT(DISTINCT sender)+me); scope.py
  n_members      INTEGER,              -- true current group size. Live from the bridge (GetJoinedGroups/events.GroupInfo, api/ingest.py _apply_wa_groups); the phone roster (ZWAGROUPMEMBER; contacts.py) fills it in when the bridge hasn't. NULL when unknown (1:1s) → UI falls back to n_participants
  is_announce    INTEGER DEFAULT 0,    -- WhatsApp's "only admins can send". A broadcast, not a conversation: scope.py keeps it out of the threading pipeline whatever its size. Bridge-only (the backup has no such field)
  in_scope       INTEGER,              -- 1 if n_participants >= SCOPE_MIN_PARTICIPANTS AND NOT is_announce; gates paid steps
  -- WhatsApp-native unread. Only the WhatsApp Web extension carries this (the iOS
  -- backup doesn't). It is a live SNAPSHOT as of wa_unread_synced_at, projected
  -- onto messages.wa_unread (the last N incoming messages). Entirely independent
  -- of the app's own read/archive model (message_triage): A chat can be
  -- WhatsApp-unread and unthread-archived at once. See api/ingest.py.
  wa_unread_count     INTEGER,           -- chat.unreadCount at last wa-web sync
  wa_marked_unread    INTEGER DEFAULT 0, -- chat.markedUnread (manual "mark unread", no count)
  wa_unread_synced_at INTEGER,           -- epoch of the sync that set the above

  -- WhatsApp's own per-chat MUTE, from the bridge (bridge/settings.go), which
  -- reads what whatsmeow already syncs out of the `regular_low` app-state
  -- collection. Unix SECONDS, matching whatsmeow's store rather than the
  -- app-state wire format (millis).
  --
  -- This is the ONLY thing that decides whether a message is worth a browser
  -- notification (server.py _notify_worthy). Muting a chat on the phone is an
  -- explicit instruction, so the app obeys it instead of guessing: Including in
  -- threads you have taken part in. Unrelated to thread_mutes, which is our own
  -- per-thread mute made in this app.
  wa_muted_until      INTEGER DEFAULT 0, -- 0 = not muted, -1 = muted forever, else the second it expires

  -- WhatsApp's own PIN, from the same place as the mute. A chat pinned there
  -- tops the chat list and stays on it under every lens.
  wa_pinned           INTEGER DEFAULT 0,
  -- A pin or unpin made in this app that the bridge has not yet confirmed on
  -- WhatsApp (bridge/mark.go). While set it wins over wa_pinned, so the list
  -- obeys you at once. The bridge's ok copies it into wa_pinned and clears it.
  -- Running out of attempts clears it too, so WhatsApp's answer wins again.
  pin_wish            INTEGER,           -- NULL = nothing pending, else 1 pin / 0 unpin
  pin_wish_at         INTEGER,           -- epoch second of the gesture, the ack key
  pin_wish_attempts   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
  msg_id       INTEGER PRIMARY KEY,    -- globally unique in the export (verified)
  chat_id      TEXT NOT NULL REFERENCES chats(chat_id),
  key_id       TEXT,                   -- WhatsApp stanza id, TRUNCATED to 17 chars by the
                                       -- iOS exporter (ZSTANZAID[:17]). Canonical dedup /
                                       -- reply-match key. NOT the full wire id (see stanza_id).
  stanza_id    TEXT,                   -- FULL WhatsApp stanza id, needed to address an
                                       -- outbound reply/reaction. wa-web/bridge rows carry
                                       -- it natively. iOS rows are recovered from
                                       -- ChatStorage.ZSTANZAID by repair_stanza_ids.py.
                                       -- NULL = unknown (send falls back to a plain quote).
  from_me      INTEGER NOT NULL,       -- 0/1
  sender       TEXT,                   -- display name (group senders identified by name)
  sender_jid   TEXT,                   -- FULL author JID (…@s.whatsapp.net / …@lid),
                                       -- needed as the ContextInfo participant to
                                       -- address a reply/reaction to a GROUP message.
                                       -- Bridge captures it live. iOS recovered from
                                       -- ChatStorage.ZMEMBERJID. NULL for 1:1 / from_me
                                       -- (the bridge derives those at send time).
  ts           INTEGER NOT NULL,       -- Unix epoch UTC (exporter already normalized)
  received_ts  INTEGER,                -- when WE received it. The bridge writes its own
                                       -- clock (epoch, live capture only). The iOS
                                       -- exporter writes a formatted LOCAL-TIME STRING
                                       -- ("2026/07/17 22:46"). So the column holds two
                                       -- types and comparing it across sources is
                                       -- meaningless: In SQLite any TEXT sorts above
                                       -- any INTEGER. Always qualify by `source`.
  read_ts      INTEGER,                -- exporter field; NULL on every row ever ingested
                                       -- (neither export path carries it). Read receipts
                                       -- live in message_receipts below, not here.
  message_type INTEGER,                -- the SOURCE's raw type enum, kept as provenance
                                       -- only: iOS ZMESSAGETYPE and the bridge's coarse
                                       -- ints disagree (iOS 2=video, bridge 2=ptt), so
                                       -- this is meaningless without `source`. Never
                                       -- key app logic on it: See classify.py.
  source       TEXT,                   -- which pipeline created the row: 'ios' | 'wa-web'
  -- Derived by classify.py at ingest, never copied from the payload (the
  -- exporter's own `meta` bool is a rendering flag that misses ~40% of system
  -- events). migrate.py replays the same rules over pre-existing rows.
  is_meta      INTEGER DEFAULT 0,      -- system / protocol event: not threaded, not shown
  is_media     INTEGER DEFAULT 0,      -- carries an attachment (bytes optional, see below)
  media_kind   TEXT,                   -- our noun for it: image|video|audio|document|
                                       -- sticker|contact. NULL when not media.
  media_missing INTEGER DEFAULT 0,     -- media the source described but had no bytes for
                                       -- (WhatsApp purges old attachments from the
                                       -- phone). Still a real message → rendered as a
                                       -- placeholder, unlike media_pending it never arrives.
  media_duration INTEGER,              -- audio/video length in SECONDS, from the bridge
                                       -- (whatsmeow AudioMessage.Seconds). NULL on every
                                       -- backup-sourced row: only the live path carries it,
                                       -- and only a live arrival can raise a notification,
                                       -- which is the one place it is read.
  text         TEXT,                   -- message text (NULL for media messages)
  media_path   TEXT,                   -- relative media path (NULL for text)
  mime         TEXT,
  caption      TEXT,                   -- caption attached to media
  is_sticker   INTEGER DEFAULT 0,
  reply_key_id TEXT,                   -- key_id of the quoted/parent message (threading)
  quoted_data  TEXT,                   -- snippet of the quoted message
  content_hash TEXT,                   -- hash(text|caption) to detect edits & cache LLM work
  thread_id    INTEGER REFERENCES threads(thread_id),  -- NULL = ungrouped / out-of-scope; thread.py
  wa_unread    INTEGER DEFAULT 0,       -- WhatsApp-native unread (projected from chats.wa_unread_count onto the last N incoming msgs). Snapshot; see chats.
  ingested_at  TEXT DEFAULT (datetime('now')),
  -- "the UI renders this row": Has media or some text/caption, and isn't a
  -- system/protocol event. THE hot predicate: Every per-chat count, badge and
  -- listing filters on it. VIRTUAL, so nothing is stored and nothing can drift:
  -- it is recomputed at read time exactly as the expression was, and a
  -- reclassification takes effect immediately. Naming it is what makes it
  -- indexable (ix_msg_vis). Mirrored by triage_sql.VISIBLE_MSG, which doctor.py
  -- asserts still agrees with this definition.
  is_visible   INTEGER GENERATED ALWAYS AS (
                 is_meta = 0 AND (is_media = 1
                   OR COALESCE(NULLIF(TRIM(text), ''),
                               NULLIF(TRIM(caption), '')) IS NOT NULL)
               ) VIRTUAL
);
CREATE INDEX IF NOT EXISTS ix_msg_ts    ON messages(ts);
CREATE INDEX IF NOT EXISTS ix_msg_key   ON messages(key_id);       -- resolve replies
CREATE INDEX IF NOT EXISTS ix_msg_reply ON messages(reply_key_id);
-- source-independent message identity: The WhatsApp stanza id. iOS ingest keys on
-- msg_id (Z_PK). Wa-web ingest (no Z_PK) dedups on (chat_id, from_me, key_id). This
-- composite is 1:1 for all post-2016-04-21 messages (pre-2016 has a legacy reused-id
-- artifact the wa-web path never touches).
CREATE INDEX IF NOT EXISTS ix_msg_ckf   ON messages(chat_id, from_me, key_id);
CREATE INDEX IF NOT EXISTS ix_msg_thread ON messages(thread_id);
-- Every per-chat count/aggregate over visible activity. Callers MUST write
-- `m.is_visible = 1`, never the bare `m.is_visible`: SQLite only treats an
-- explicit equality as an index constraint, and with the bare form the planner
-- falls back to a plain chat_id scan and re-reads the row (876ms vs 18ms).
-- `thread_id` is a payload column, not a search one: chat_stats' recompute has to
-- ask whether each message sits in a muted thread, and without it here that scan
-- leaves the index for the row on every message (445ms vs 335ms full rebuild).
-- Widened 2026-08-24, so migrate.py drops the 4-column one to let this replace it.
CREATE INDEX IF NOT EXISTS ix_msg_vis
  ON messages(chat_id, is_visible, from_me, ts, thread_id);
-- Newest-first paging within a chat. Without ts in the index the message list
-- sorts the whole chat to take 100 rows (175ms on the 138k-message chat, 1.3ms
-- with it). Supersedes the old ix_msg_chat(chat_id), which was a prefix of this.
-- migrate.py drops it, along with ix_msg_from (two distinct values over 310k rows).
CREATE INDEX IF NOT EXISTS ix_msg_chat_ts ON messages(chat_id, ts);
-- Unread rows are a tiny minority. A partial index keeps the per-chat/per-thread
-- unread counts + "show unread" filters cheap without bloating the message table.
CREATE INDEX IF NOT EXISTS ix_msg_wa_unread ON messages(chat_id, thread_id) WHERE wa_unread = 1;

-- Reactions: Whatsapp-chat-exporter v0.13 leaves the JSON "reactions" empty, so
-- we recover them straight from the backup's ChatStorage.ZWAMESSAGEINFO protobuf
-- (repair_stanza_ids.import_reactions). `actor` is the reaction's own key id (the
-- backup doesn't record the reactor's identity), which keeps the (msg_id, actor)
-- PK unique per reaction. The UI shows emoji + count. server.py _MSG_SELECT
-- aggregates them onto each message.
--   from_me  is this reaction MINE? Only the live path can say: The bridge reads
--            it off the envelope (events.Message IsFromMe), while the backup
--            protobuf names no reactor at all and leaves it 0. So it is "known
--            to be mine", never "known to be someone else's", which is why the
--            UI only ever uses it to offer taking a reaction back, and a false 0
--            costs a re-react rather than a wrong claim.
CREATE TABLE IF NOT EXISTS reactions (
  msg_id  INTEGER NOT NULL REFERENCES messages(msg_id),
  actor   TEXT,
  emoji   TEXT,
  ts      INTEGER,
  from_me INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (msg_id, actor)
);

-- Delivery/read receipts on MY OWN sent messages: What WhatsApp draws as the
-- grey ✓✓ / blue ✓✓. Captured live by the bridge (bridge/receipt.go, from
-- events.Receipt) and by nothing else: WhatsApp pushes a receipt once, to
-- whichever of my devices is connected at that moment, so a message sent before
-- the bridge existed has no receipt anywhere to recover. That absence is the
-- point of the per-message rows below: A message with no rows is "we don't
-- know", NOT "undelivered", and server.py renders no ticks for it.
--
-- One row per (message, recipient, kind) rather than a pair of columns on
-- `messages`. The recipient dimension is what makes a group honest: WhatsApp
-- only turns the ticks blue once EVERYONE has read, so we need to count distinct
-- readers against chats.n_members, not just record that someone read. It also
-- makes the write idempotent: WhatsApp re-sends receipts freely, and a replayed
-- one collides on the PK instead of double-counting.
--   actor  the recipient's JID, LID-normalized to their phone JID (bridge side),
--          so one person reading can't be counted as two
--   kind   'delivered' | 'read' | 'played'. 'played' is a voice note or view-once
--          media opened. It implies read, and WhatsApp shows the same blue ticks.
CREATE TABLE IF NOT EXISTS message_receipts (
  msg_id INTEGER NOT NULL REFERENCES messages(msg_id) ON DELETE CASCADE,
  actor  TEXT NOT NULL,
  kind   TEXT NOT NULL CHECK (kind IN ('delivered','read','played')),
  ts     INTEGER,
  PRIMARY KEY (msg_id, actor, kind)
);

-- --------------------------------------------------------- enrichment layer --
-- Populated by later pipeline steps. Mirrors the news stack (Gemini + numpy +
-- scikit-learn). Kept in separate tables so re-running analysis never touches
-- the raw layer.

-- REMOVED: The per-message `embeddings` table (first-cut semantic layer). Threads
-- are the semantic unit now: One vector per thread in `thread_embeddings` below
-- drives merge, topic clustering, and semantic search. Per-message vectors were a
-- ~0.45 GB dead weight and are no longer built or read.

-- Threads: Concrete, time-bounded exchanges within one chat (the temporal layer).
-- Built deterministically by thread.py (Phase A: One per in-scope chat-day),
-- later merged across days (Phase B) and disentangled on busy days (Phase C).
-- stable_key = hash(chat_id | earliest msg_id) survives re-runs and cross-day
-- merges (a merged thread inherits the earliest constituent's key) → idempotent
-- re-threading + a stable handle for the deferred archive/hide feature.
CREATE TABLE IF NOT EXISTS threads (
  thread_id      INTEGER PRIMARY KEY,
  chat_id        TEXT REFERENCES chats(chat_id),
  stable_key     TEXT UNIQUE,
  label          TEXT,
  summary        TEXT,                -- one-line gist (card + topic labeler)
  summary_long   TEXT,                -- length-adaptive recap (thread drill-down)
  start_ts       INTEGER,
  end_ts         INTEGER,
  last_active_ts INTEGER,             -- drives the Phase B "open leader" merge window
  n_msgs         INTEGER,
  method         TEXT,                -- daywindow | replygraph | llm_disentangle | merged
  created_at     TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_thread_chat ON threads(chat_id);
CREATE INDEX IF NOT EXISTS ix_thread_active ON threads(last_active_ts);

-- Triage state: The app's record of what you have dealt with, held PER MESSAGE.
-- Archiving or snoozing anything (a thread, a chat, a topic) marks every message
-- it covers. A thread/chat is listed while it still holds a message with no mark.
-- Nothing else decides visibility.
--
-- Per message, rather than per thread, because thread identity is DERIVED and not
-- stable: Threads are re-cut on every analyze/refine run, so a thread-level marker
-- either gets carried onto messages it never covered (merge_threads keeps the
-- earliest constituent's stable_key while absorbing later messages) or is lost
-- outright (a re-cut mints a stable_key that never existed, carrying no marker).
-- Both silently un-archived things: 19 of 991 marked threads on 2026-07-30, one
-- dating to 2017. A mark on a message can't drift: The message is the thing you
-- actually saw. See git log for the two watermark patches this replaces.
--
-- The mark is the only fact stored. There is no watermark and nothing to compare
-- timestamps against. A message that arrives later is simply unmarked, so it
-- surfaces: Including one that joins an archived thread by re-threading, which is
-- the case the old model got wrong (it hid messages you had never seen).
--
-- Only messages the UI renders and that aren't mine can hold a scope open (see
-- server.py _open_sql), but a triage gesture marks EVERY message in its scope,
-- including mine and the invisible system rows: A later reclassification that
-- makes an old row visible must not resurface something you dismissed.
--
--   archived_at    epoch of the archive gesture. NULL = not archived. Shared by
--                  every message one gesture covered, which is what scopes its
--                  Undo (see server.py _unarchive_where). A re-archive only
--                  stamps messages that are still unmarked, so undoing it can't
--                  reopen what an earlier archive covered.
--   snoozed_until  epoch wake time. NULL = not snoozed. Hidden while in the
--                  future, so a snooze lapses by itself with no sweeper.
-- Both NULL is a no-op row (the endpoints delete those).
--
-- ON DELETE CASCADE keeps it honest if a message row goes. The two places that
-- re-key a message instead of updating it in place (ingest.reconcile_placeholder,
-- merge_lid_chats) carry the marks across by hand: Without that, a phone backup
-- would resurface everything archived since the previous one.
CREATE TABLE IF NOT EXISTS message_triage (
  msg_id        INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  archived_at   INTEGER,
  snoozed_until INTEGER
);
-- Undo scans by gesture. The Snoozed view scans by wake time. Partial, so the
-- index only carries the rows that have the column set.
CREATE INDEX IF NOT EXISTS ix_triage_archived ON message_triage(archived_at)
  WHERE archived_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_triage_snoozed ON message_triage(snoozed_until)
  WHERE snoozed_until IS NOT NULL;

-- Muted threads: The one deliberate exception to "nothing is keyed by thread".
--
-- Archive and snooze hide what you HAVE seen. Mute has to hide what hasn't
-- arrived yet ("stop showing me this conversation"), and a per-message mark
-- cannot express that: A message that lands later is simply unmarked, which is
-- the very mechanism that resurfaces an archived thread. So mute needs a scope
-- handle, and threads.stable_key is the only stable one there is.
--
-- Why keying by thread is safe HERE when it was not for archive (message_triage
-- above): The two drift in opposite directions.
--   * Archive keyed by thread drifted onto messages it never covered, so it HID
--     things you had never seen. Silent, and what you lose is data.
--   * Mute keyed by stable_key fails the other way. A re-cut that mints a new
--     key (an older message backfilling into the day changes
--     hash(chat_id | earliest msg_id)) LOSES the mute and the thread comes BACK.
--     Loud, self-correcting, one keystroke to redo.
-- Merge is the third case and lands right by construction: merge_threads keeps
-- the earliest constituent's stable_key, so a muted thread that absorbs later
-- messages stays muted, which is exactly what muting a conversation means.
--
-- NO foreign key to threads(stable_key), deliberately. Thread rows are upserted
-- on every analyze/refine run, and ON DELETE CASCADE would drop the mute the
-- first time a row was recreated rather than updated. A mute has to outlive the
-- row it points at. An orphaned key costs a few bytes and revives correctly if
-- that thread is ever cut the same way again, so nothing sweeps them.
CREATE TABLE IF NOT EXISTS thread_mutes (
  stable_key TEXT PRIMARY KEY,
  muted_at   INTEGER NOT NULL
);

-- ------------------------------------------------------- derived chat stats --
-- The per-chat facts behind the chat list, precomputed. Answering them live cost
-- 4913ms for one page load, because "is this chat archived" is a scan of every
-- message in it and the biggest chat holds 138k. See docs/query-performance.md.
--
-- Only CLOCK-INDEPENDENT facts live here. Snooze state is a comparison against
-- now(), so it can never be cached. It stays live off ix_triage_snoozed, which
-- covers ~10 rows in the whole corpus.
--
-- Derived state, so it can go stale. Three things keep it honest:
--   1. the triggers below flag any chat whose messages or marks changed,
--   2. a full rebuild is 218ms, so the server rebuilds at startup and migrate.py
--      rebuilds after every schema change: No drift outlives a deploy,
--   3. doctor.py asserts it equals a from-scratch recompute.
-- A chat with no visible messages has NO row here (chat_stats.prune), which is
-- what replaces the old `visible > 0` filter on the chat list.
CREATE TABLE IF NOT EXISTS chat_stats (
  chat_id    TEXT PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE,
  n_vis      INTEGER NOT NULL,   -- visible messages
  n_in       INTEGER NOT NULL,   -- of those, incoming: Picks the activity half
  -- Three narrowings of "when did this chat last move", because the chat list
  -- may only name a message the chat itself will show (chat_stats.shown_ts_sql).
  last_ts    INTEGER,            -- newest visible message
  feed_ts    INTEGER,            -- ...that is not in a muted thread
  open_ts    INTEGER,            -- ...and carries no archive mark either
  unarch_all INTEGER NOT NULL,   -- visible messages carrying no archive mark
  unarch_in  INTEGER NOT NULL    -- same, incoming only
);

-- The chats whose stats are out of date. The triggers below never do arithmetic:
-- their only claim is "this chat changed". That is the whole safety argument: An
-- incremental counter can drift in ways that stay invisible until a badge is
-- wrong, but a dirty mark can only ever be too eager, and being too eager costs
-- one recompute of one chat.
CREATE TABLE IF NOT EXISTS chat_stats_dirty (chat_id TEXT PRIMARY KEY);

-- NB: A trigger body inherits the conflict-resolution policy of the statement
-- that FIRED it, so an `INSERT OR IGNORE` here is overridden by the archive
-- upsert's ON CONFLICT and raises IntegrityError instead. Hence the explicit
-- NOT EXISTS guards.
--
-- These read only real columns (chat_id, msg_id), never a generated one, so they
-- do not depend on a SQLite version that exposes is_visible to NEW/OLD.
CREATE TRIGGER IF NOT EXISTS chat_stats_msg_ai AFTER INSERT ON messages BEGIN
  INSERT INTO chat_stats_dirty SELECT NEW.chat_id WHERE NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = NEW.chat_id);
END;
CREATE TRIGGER IF NOT EXISTS chat_stats_msg_ad AFTER DELETE ON messages BEGIN
  INSERT INTO chat_stats_dirty SELECT OLD.chat_id WHERE NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = OLD.chat_id);
END;
-- Both sides, so re-keying a chat (merge_lid_chats) settles the old id and the
-- new one.
CREATE TRIGGER IF NOT EXISTS chat_stats_msg_au AFTER UPDATE ON messages BEGIN
  INSERT INTO chat_stats_dirty SELECT OLD.chat_id WHERE NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = OLD.chat_id);
  INSERT INTO chat_stats_dirty SELECT NEW.chat_id WHERE NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = NEW.chat_id);
END;

-- message_triage: One PK lookup to find the chat.
CREATE TRIGGER IF NOT EXISTS chat_stats_tri_ai AFTER INSERT ON message_triage BEGIN
  INSERT INTO chat_stats_dirty SELECT m.chat_id FROM messages m
   WHERE m.msg_id = NEW.msg_id AND NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = m.chat_id);
END;
CREATE TRIGGER IF NOT EXISTS chat_stats_tri_ad AFTER DELETE ON message_triage BEGIN
  INSERT INTO chat_stats_dirty SELECT m.chat_id FROM messages m
   WHERE m.msg_id = OLD.msg_id AND NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = m.chat_id);
END;
CREATE TRIGGER IF NOT EXISTS chat_stats_tri_au AFTER UPDATE ON message_triage BEGIN
  INSERT INTO chat_stats_dirty SELECT m.chat_id FROM messages m
   WHERE m.msg_id = NEW.msg_id AND NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = m.chat_id);
END;

-- thread_mutes: A mute moves feed_ts/open_ts without touching a message or a
-- mark, so it needs its own pair. Keyed by stable_key, hence the hop through
-- threads. DISTINCT because one key can name more than one thread row.
CREATE TRIGGER IF NOT EXISTS chat_stats_mute_ai AFTER INSERT ON thread_mutes BEGIN
  INSERT INTO chat_stats_dirty SELECT DISTINCT t.chat_id FROM threads t
   WHERE t.stable_key = NEW.stable_key AND NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = t.chat_id);
END;
CREATE TRIGGER IF NOT EXISTS chat_stats_mute_ad AFTER DELETE ON thread_mutes BEGIN
  INSERT INTO chat_stats_dirty SELECT DISTINCT t.chat_id FROM threads t
   WHERE t.stable_key = OLD.stable_key AND NOT EXISTS
    (SELECT 1 FROM chat_stats_dirty d WHERE d.chat_id = t.chat_id);
END;

-- Saved / bookmarked messages: An explicit user collection (the "Saved" view),
-- keyed by msg_id. Single-user app, so no user_id (unlike ~/Code/news' per-user
-- bookmarks). Toggle = insert/delete. The Saved view ranks by saved_at desc.
-- ON DELETE CASCADE so a message purged by a rebuild takes its bookmark with it.
-- In practice messages are never deleted (upsert-only), so a save is durable.
CREATE TABLE IF NOT EXISTS saved_messages (
  msg_id   INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  saved_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS ix_saved_at ON saved_messages(saved_at);

-- Disentanglement complaints, in the reader's own words: `f` in the thread view
-- says "this cut is wrong" and why. Write-only from the app. Read by hand when
-- working on threading quality (docs/threading-design.md).
--
-- It SNAPSHOTS the cut rather than pointing at it. Thread identity is derived and
-- re-cut on every analyze/refine run (see message_triage above), so by the time
-- anyone reads these the thread_id may name a different set of messages, or
-- none. `msg_ids` is what was actually on screen and stays true. thread_id and
-- label are context for reading the row, never something to join on. For the
-- same reason there is no foreign key: The flag must outlive the thread.
CREATE TABLE IF NOT EXISTS thread_flags (
  id         INTEGER PRIMARY KEY,
  thread_id  INTEGER NOT NULL,
  chat_id    TEXT,
  label      TEXT,                 -- the thread's label/summary when flagged
  msg_ids    TEXT NOT NULL,        -- JSON array: the messages the cut held
  reason     TEXT NOT NULL,        -- what's wrong with it
  created_at TEXT DEFAULT (datetime('now'))
);

-- Browsers subscribed to Web Push (push.py). One row per browser per device,
-- because that is exactly what a subscription addresses: It is minted by that
-- browser's own push service and reaches nothing else. `endpoint` is the URL to
-- POST to, `p256dh`/`auth` are the keys its payload is encrypted with.
--
-- `last_ts` is that device's own watermark over messages.ts. It starts at
-- subscribe time so a phone that signs up today is told what arrives from today,
-- and not the backlog the laptop already showed.
--
-- `origin` is the Origin header of the last subscribe, NULL where it was absent
-- or the row predates it. Tracking only: A domain move strands the old origin's
-- subscriptions, and this is how to tell them apart.
CREATE TABLE IF NOT EXISTS push_subscriptions (
  endpoint   TEXT PRIMARY KEY,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  ua         TEXT,
  created_ts INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  last_ts    INTEGER NOT NULL DEFAULT 0,
  origin     TEXT
);

-- Why a notification appeared, on both sides of the wire (server.py push_new /
-- push_triage, and web/public/sw.js `report`). Pure diagnostics: Nothing reads
-- it but me, via `ut push-log`.
--
-- It exists because the notification a reader complains about is drawn in the
-- SERVICE WORKER, and the worker was unobservable. The server could only ever
-- prove what it sent, while every rule that decides whether to redraw, close or
-- suppress one runs on the device. Three reports of a days-old reaction
-- re-announcing itself (app feedback #6/#8/#10) survived a fix aimed at exactly
-- that, and there was no evidence to say which half was wrong. See
-- docs/notification-clearing.md.
--
-- `side` says who wrote the row, 'server' or 'worker', and the two are meant to
-- be read as pairs: One fan-out, then what each device did with it. `device` is
-- the last 12 characters of the push endpoint, enough to tell the phone from the
-- laptop without copying a URL that addresses them. `detail` is JSON, shaped per
-- kind, and deliberately unindexed: This is a log to read, not a table to query.
--
-- Pruned to PUSH_LOG_KEEP_DAYS by the nightly refine.sh. Free to truncate at any time.
CREATE TABLE IF NOT EXISTS push_log (
  id     INTEGER PRIMARY KEY,
  ts     INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  side   TEXT NOT NULL CHECK (side IN ('server','worker')),
  kind   TEXT NOT NULL,
  device TEXT,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_push_log_ts ON push_log(ts DESC);

-- Ideas and gripes about the APP, in my own words, typed into the hamburger
-- menu wherever I happened to notice one. Write-only from the app: There is no
-- read or delete UI, because the whole point is to get the thought out of the
-- way in one gesture and read the pile later, at a keyboard. Pull them with
-- `ut feedback`, drop one with `ut feedback-done <id>`.
--
-- `url` and `view` record WHERE the note was written, which is most of what
-- makes a one-line gripe actionable ("this is cramped" means nothing without
-- the screen). `url` is the SPA route (path + query), not the full location:
-- the host is always the same one. `view` is the primary view that route
-- belongs to (chats/interests/saved/snoozed/search/muted), which survives a
-- route rename.
--
-- Sibling of thread_flags above, and deliberately separate: That one is about
-- the DATA (this cut is wrong) and snapshots the messages, this one is about
-- the SOFTWARE and snapshots the screen.
--
-- A built or rejected note is MARKED (done_at), never deleted. Deleting freed
-- its id: `id INTEGER PRIMARY KEY` is the rowid, and without AUTOINCREMENT the
-- next note takes max(id)+1 back. So a code comment citing "feedback #N" could
-- come to point at a different note, which is what happened to #11 on
-- 2026-09-21. Marking also keeps the record of what was asked and when it
-- shipped, and makes the one mutating verb in unthread-maint reversible.
-- Last column, because migrate.py adds it to existing DBs with ALTER TABLE,
-- which can only append: This way both layouts match.
CREATE TABLE IF NOT EXISTS app_feedback (
  id      INTEGER PRIMARY KEY,
  ts      INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  note    TEXT NOT NULL,
  url     TEXT,
  view    TEXT,
  done_at INTEGER
);

-- Audit trail of user-initiated mutations (archive/unarchive, snooze/unsnooze,
-- save, send, react): One row per mutating /api request, written by server.py's
-- log_actions middleware. Write-only: The app never reads it, and nothing depends
-- on it, so it can be truncated freely.
--
-- It exists because message_triage is STATE, not history: An unarchive clears the
-- marks it undid, leaving no evidence the archive ever happened. When an archived
-- chat turns up in the list again this is the only record of when you hid it, and
-- of what the gesture covered. `detail` carries the JSON an endpoint chose to keep (a bulk
-- archive's thread count, the watermarks it set). Read it with `ut actions`.
CREATE TABLE IF NOT EXISTS action_log (
  id       INTEGER PRIMARY KEY,
  ts       INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  method   TEXT NOT NULL,
  path     TEXT NOT NULL,
  status   INTEGER,
  ms       INTEGER,
  detail   TEXT
);
CREATE INDEX IF NOT EXISTS idx_action_log_ts ON action_log(ts DESC);

-- WhatsApp read-state write-back ledger: The fire-once record for the extension
-- pushing our triage back onto the live WhatsApp account (archive/snooze → mark
-- the chat READ in WhatsApp, a snooze that lapses by time → mark it UNREAD again).
-- See docs/wa-readstate-writeback.md. This is a LEDGER, not a queue: The set of
-- pending actions is computed on demand from message_triage (a chat archived/
-- snoozed at time E ⇒ one action keyed by that event ts), and a row here
-- records that an action already ran (or terminally failed) so it never fires
-- twice. Re-archiving moves the event ts → a new key → a new action. Keying on the
-- event ts (not just chat+action) is what makes it fire-once-per-event yet re-arm
-- on a fresh triage. Purely app/extension state. Never touched by the pipeline.
--   action   'read' | 'unread': What to do in WhatsApp Web
--   event_ts  the triage event that generated it: The archive gesture
--             (archive-read), the snooze's wake time (snooze-read), or the
--             moment a snooze lapsed (wake-unread). See _pending_actions_sql.
--   status   'ok' | 'stale' | 'gave_up' are terminal. 'error' is retried until
--            attempts hits the cap, then parked as 'gave_up'
CREATE TABLE IF NOT EXISTS wa_state_sync (
  chat_id    TEXT NOT NULL,
  action     TEXT NOT NULL CHECK (action IN ('read','unread')),
  event_ts   INTEGER NOT NULL,
  status     TEXT NOT NULL,
  attempts   INTEGER NOT NULL DEFAULT 0,
  detail     TEXT,
  updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  PRIMARY KEY (chat_id, action, event_ts)
);

-- Outbound send queue: messages/reactions the user composes IN unthread for the
-- bridge to send on the live WhatsApp account (q react / r reply / a plain-reply).
-- See docs/wa-send.md. Unlike wa_state_sync (a computed-on-demand ledger), this IS
-- a real queue: The web app enqueues one row per user action. The bridge polls
-- 'pending' rows, sends them via whatsmeow, and acks the outcome. Fire-once is via
-- action_id (a UUID minted by the web app) + a deterministic WhatsApp message id, so
-- a poll retry can't double-send. Purely app/bridge state. Never touched by the
-- pipeline.
--   kind    'text' (plain reply to chat) | 'reply' (quoted) | 'react' (emoji)
--   body    the message text, or the reaction emoji ('' clears a prior reaction)
--   target_*  reply/react only: The quoted message's full stanza id + sender JID +
--             from_me (NULL for a plain 'text' send)
--   status  'sent' is terminal. 'error' retried until attempts hits the cap, then
--           parked 'gave_up'. 'pending' until the bridge acks. 'cancelled' is a
--           scheduled send I took back before it went out.
--   send_at   scheduled send (text/reply only): Held back until this epoch
--             second. NULL sends at once. A row more than 3 minutes past when
--             it was due is held until the user sends or cancels it
--             (api/ingest.py SEND_STALE_AFTER_S).
CREATE TABLE IF NOT EXISTS wa_send_queue (
  action_id          TEXT PRIMARY KEY,      -- UUID minted by the web app
  chat_id            TEXT NOT NULL,
  kind               TEXT NOT NULL
                     CHECK (kind IN ('text','reply','react','edit','image')),
  body               TEXT NOT NULL,         -- the text, or an image's caption
  target_stanza_id   TEXT,
  target_participant TEXT,
  target_from_me     INTEGER,
  target_body        TEXT,
  -- 'image' only: The pasted bytes, parked under MEDIA_CACHE_DIR/outbox until the
  -- bridge has fetched and sent them (then deleted on the ack). Not in the queue
  -- row itself: A few MB of BLOB per send would sit in the hot archive DB.
  media_path         TEXT,
  media_mime         TEXT,
  -- The people this message @-mentions, as a JSON array of full JIDs. Resolved
  -- from the `@<digits>` in `body` at enqueue time (server._mention_jids), since
  -- that is the last point that still has the archive to resolve them against.
  -- The bridge puts them in ContextInfo.MentionedJID, which is what makes a
  -- WhatsApp client render the digits as a name and ping the person.
  mentions           TEXT,
  send_at            INTEGER,
  status             TEXT NOT NULL DEFAULT 'pending',
  attempts           INTEGER NOT NULL DEFAULT 0,
  detail             TEXT,
  created_at         INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  updated_at         INTEGER NOT NULL DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS ix_send_pending ON wa_send_queue(created_at) WHERE status = 'pending';

-- One vector per thread (NOT per message): Phase B. Far fewer, more meaningful
-- vectors than the per-message `embeddings` table.
CREATE TABLE IF NOT EXISTS thread_embeddings (
  thread_id    INTEGER PRIMARY KEY REFERENCES threads(thread_id),
  model        TEXT NOT NULL,
  dim          INTEGER NOT NULL,
  vector       BLOB NOT NULL,         -- float32 little-endian
  content_hash TEXT,                  -- hash of concatenated text → re-embed on change
  embedded_at  TEXT DEFAULT (datetime('now'))
);

-- Search passages (search_index.py): One chat's conversation cut where it goes
-- quiet, each with one retrieval vector. Every chat, not only the threaded
-- groups. A passage is identified by its first message, so new messages only
-- ever change a chat's LAST passage. The vector is float16: ~40k passages stay
-- ~60 MB in the server's memory, and cosine ranking does not need the precision.
CREATE TABLE IF NOT EXISTS search_chunks (
  chunk_id     INTEGER PRIMARY KEY,
  chat_id      TEXT NOT NULL,
  first_msg_id INTEGER NOT NULL,
  start_ts     INTEGER NOT NULL,
  end_ts       INTEGER NOT NULL,
  n_msgs       INTEGER NOT NULL,
  content_hash TEXT NOT NULL,            -- of the embedded text: Re-embed on change
  vector       BLOB NOT NULL,            -- float16 little-endian, unit-normed
  embedded_at  TEXT DEFAULT (datetime('now')),
  UNIQUE (chat_id, first_msg_id)
);
CREATE INDEX IF NOT EXISTS idx_search_chunks_span ON search_chunks(chat_id, start_ts);
-- search_index.py reuses a vector by its text before paying for one.
CREATE INDEX IF NOT EXISTS idx_search_chunks_hash ON search_chunks(content_hash);

-- Content-addressed embedding cache: Keyed by the TEXT's content hash, NOT by
-- thread_id, so it survives thread.py's reset (which sweeps orphan
-- thread_embeddings each refine). embed_threads.py checks here before calling
-- Gemini and writes through on every embed, so re-running refine over unchanged
-- days re-embeds nothing (the vectors are recovered from this table for free).
CREATE TABLE IF NOT EXISTS embedding_cache (
  content_hash TEXT NOT NULL,
  model        TEXT NOT NULL,
  dim          INTEGER NOT NULL,
  vector       BLOB NOT NULL,         -- float32 little-endian
  created_at   TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (content_hash, model, dim)
);

-- Topics: Abstract themes that group threads, possibly across chats (redefined
-- from the first-cut per-message clustering). Built by clustering thread vectors.
CREATE TABLE IF NOT EXISTS topics (
  topic_id   INTEGER PRIMARY KEY,
  chat_id    TEXT REFERENCES chats(chat_id),   -- NULL = cross-chat topic
  label      TEXT,
  summary    TEXT,
  method     TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS thread_topics (
  thread_id INTEGER NOT NULL REFERENCES threads(thread_id),
  topic_id  INTEGER NOT NULL REFERENCES topics(topic_id),
  score     REAL,
  PRIMARY KEY (thread_id, topic_id)
);

-- REMOVED: `message_topics` (first-cut per-message topic membership). Superseded
-- by `thread_topics` above: Topics group threads, not messages.

-- REMOVED: The `importance` table + threads.importance/n_important/
-- importance_reasons columns (the heuristic per-message scorer and its
-- thread-level rollup). Retired 2026-07-07: The heuristic ranking was noisy and
-- is being replaced by manual curation (starred topics/groups, curated keywords).
-- The raw messages it scored are untouched. Nothing reads a score anymore.

-- One row per pipeline STEP, written by pipeline_log.py after the step returns.
-- Answers "was that normal?": The pipeline re-cuts every thread on every run, so
-- the thread count legitimately moves, but nothing recorded how far or which step
-- moved it. threads.created_at shows creations only. Deletions left no trace, so
-- a 34% overnight swing could only be judged against a number someone happened to
-- write down. Each row is a full snapshot of the counts, so a step's effect is the
-- diff against the previous row and a run's effect is the diff against 'start'.
--
-- llm_artifacts/embeddings are cumulative on purpose: Their diff is exactly the
-- work that was NOT served from cache, i.e. what a run actually paid for.
CREATE TABLE IF NOT EXISTS pipeline_steps (
  id             INTEGER PRIMARY KEY,
  run_id         INTEGER NOT NULL,    -- epoch seconds at run start; groups a run's steps
  pipeline       TEXT NOT NULL,       -- analyze | refine | interests
  step           TEXT NOT NULL,       -- 'start', then the step just completed
  ts_ms          INTEGER NOT NULL,
  elapsed_ms     INTEGER,             -- since the previous step of this run
  messages       INTEGER,
  in_scope_msgs  INTEGER,
  threads        INTEGER,
  threaded_msgs  INTEGER,
  topics         INTEGER,
  marks          INTEGER,             -- message_triage rows
  llm_artifacts  INTEGER,             -- cumulative; diff = LLM calls this step paid for
  embeddings     INTEGER,             -- cumulative; diff = vectors this step paid for
  interest_hits  INTEGER,             -- cumulative verdicts; diff = messages judged
  interest_accepts INTEGER            -- cumulative accepts; diff = what surfaced
);
CREATE INDEX IF NOT EXISTS ix_pipeline_run ON pipeline_steps(run_id);

-- Per-chat change gate for the nightly refine (refine_gate.py): The message-set
-- signature each chat had after its last completed refine. A chat whose current
-- signature matches is skipped by the scoped nightly pass (refine.sh
-- --if-changed). A bare refine.sh run stays a full, unscoped pass. Snapshot
-- taken BEFORE the run and committed only on success, so a sync landing
-- mid-refine is never marked processed (same discipline as the run-level
-- .refine-sig marker).
CREATE TABLE IF NOT EXISTS refine_chat_sigs (
  chat_id TEXT PRIMARY KEY,
  sig     TEXT NOT NULL                -- msg COUNT ':' MAX(ingested_at)
);

-- Generic cache for LLM/API outputs (summaries, analyses), keyed so we never
-- pay to recompute the same thing: input_hash invalidates on content change.
CREATE TABLE IF NOT EXISTS llm_artifacts (
  id         INTEGER PRIMARY KEY,
  scope      TEXT NOT NULL,           -- message | chat | thread | topic
  scope_id   TEXT NOT NULL,
  kind       TEXT NOT NULL,           -- summary | sentiment | action_items | ...
  model      TEXT,
  prompt_ver TEXT,
  input_hash TEXT,
  output     TEXT,
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE (scope, scope_id, kind, model, prompt_ver, input_hash)
);

-- Contact-name resolution for group senders. messages.sender is the exporter's
-- bare identifier: A WhatsApp LID (privacy id, e.g. 66900000002994) or a raw
-- phone number, because the exporter does not resolve LIDs to people. This map
-- is rebuilt by contacts.py from the iPhone backup's own WhatsApp DBs
-- (ChatStorage.sqlite: ZWAPROFILEPUSHNAME, ZWAGROUPMEMBER, ContactsV2.sqlite:
-- ZWAADDRESSBOOKCONTACT.ZLID). jid_key is the bare-digit key that equals
-- messages.sender, so the server resolves a display name with a simple LEFT JOIN
-- + COALESCE(name, sender). Derived/rebuildable: Dropping it only loses names.
CREATE TABLE IF NOT EXISTS contacts (
  jid_key    TEXT PRIMARY KEY,        -- bare digits: LID or phone; == messages.sender
  name       TEXT,                    -- best available display name
  phone      TEXT,                    -- E.164 if the LID/number maps to one
  source     TEXT,                    -- addressbook | groupmember | pushname
  updated_at TEXT DEFAULT (datetime('now'))
);

-- The bridge's group metadata (bridge/group.go), kept per group whether or not
-- the chat has a row yet. Being added to a group sends its name at once, often
-- minutes before the first message creates the chat row, and the projection
-- onto `chats` only updates rows that exist. So the name is held here and
-- applied when that first message lands (api/ingest._apply_wa_groups).
CREATE TABLE IF NOT EXISTS wa_groups (
  chat_id      TEXT PRIMARY KEY,
  name         TEXT,
  announce     INTEGER NOT NULL DEFAULT 0,
  member_count INTEGER,
  updated_at   TEXT DEFAULT (datetime('now'))
);

-- Provenance of each ingest run.
CREATE TABLE IF NOT EXISTS ingest_runs (
  id            INTEGER PRIMARY KEY,
  started_at    TEXT,
  finished_at   TEXT,
  source_dir    TEXT,
  chats_seen    INTEGER,
  messages_seen INTEGER,
  messages_new  INTEGER
);

-- Preview-quality, self-contained copies of message media (cache_media.py), so
-- the app no longer depends on the ~2GB extracted backup tree being present:
-- images/videos are transcoded down (WebP / 480p), audio copied as-is. Files
-- live under config.MEDIA_CACHE_DIR named "<msg_id>.<ext>". The server serves
-- from here first and falls back to the raw MEDIA_ROOT tree on a miss. Purely a
-- cache: Rebuildable from MEDIA_ROOT and safe to prune (e.g. by archive age).
CREATE TABLE IF NOT EXISTS media_cache (
  msg_id     INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,           -- image | video | audio
  rel_path   TEXT NOT NULL,           -- path under MEDIA_CACHE_DIR, e.g. "12345.webp"
  mime       TEXT NOT NULL,           -- served content-type, e.g. image/webp
  bytes      INTEGER NOT NULL,
  created_at TEXT DEFAULT (datetime('now'))
);

-- ------------------------------------------------------------ voice transcripts --
-- What a voice message says, so it can be read instead of listened to (app
-- feedback #9). One row per transcribed message.
--
-- Keyed by msg_id but DEDUPED by audio_sha256: A wa-web message arrives as a
-- negative placeholder row and is later superseded by the phone backfill, which
-- drops that row and re-ingests the same audio under a positive msg_id. Without
-- the hash every backfill would re-pay for a transcript we already have, so the
-- LLM cache is keyed by the hash (llm_artifacts, scope='message',
-- kind='transcript') and this table is only the attachment to a message.
--
-- `summary` is NULL for anything under TRANSCRIBE_SUMMARY_MIN_WORDS: A short
-- message is its own summary. `failed` records the calls that can never succeed
-- (Gemini answers RECITATION on some long monologues, and loops past its output
-- budget on others), so a re-run skips them instead of paying again.
CREATE TABLE IF NOT EXISTS voice_transcripts (
  msg_id       INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  audio_sha256 TEXT NOT NULL,
  lang         TEXT,                    -- ISO 639-1, as the model heard it
  text         TEXT,                    -- NULL when failed is set
  n_words      INTEGER,
  summary      TEXT,                    -- NULL under the word floor, or when failed
  failed       TEXT,                    -- the terminal reason, e.g. RECITATION
  model        TEXT,
  prompt_ver   TEXT,
  created_at   TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_voice_transcripts_hash
  ON voice_transcripts(audio_sha256);

-- ----------------------------------------------------------- image descriptions --
-- What an image shows and the text on it (describe_images.py), so threading can
-- place it and search can find it. The hash lets an image that was sent twice
-- reuse its description.
CREATE TABLE IF NOT EXISTS image_descriptions (
  msg_id       INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  image_sha256 TEXT NOT NULL,
  description  TEXT,                    -- NULL when failed is set
  text         TEXT,                    -- NULL when the image has none, or when failed
  failed       TEXT,                    -- the terminal reason, e.g. SAFETY
  model        TEXT,
  prompt_ver   TEXT,
  created_at   TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_image_descriptions_hash
  ON image_descriptions(image_sha256);

-- ------------------------------------------------------------------ interests --
-- Things the user tracks across the WHOLE archive, including the ~87% of messages
-- that never get threaded (and so can never reach a topic). See
-- a private design note.
--
-- An interest is defined by PROSE. Recall is FTS over LLM-expanded terms
-- (interest_terms), precision is a flash-lite judge reading that prose
-- (interest_hits). A cluster label from cluster_threads.py is just an
-- auto-sourced, unsubscribed interest: Same table, same pipeline.
CREATE TABLE IF NOT EXISTS interests (
  interest_id  INTEGER PRIMARY KEY,
  -- The list title, always MODEL-GENERATED from the prose and never typed: The
  -- reader fills in one box (decision 28). NULLABLE on purpose: A name we could
  -- not generate is absent, and the UI drops the title line and shows the prose.
  -- The old fallback wrote the description truncated to 48 chars in here, which
  -- put half a sentence where a name goes and could not be told from one.
  label        TEXT,
  description  TEXT,                            -- the prose the judge reads
  source       TEXT NOT NULL DEFAULT 'user',    -- 'user' | 'auto'
  subscribed   INTEGER NOT NULL DEFAULT 0,
  version      INTEGER NOT NULL DEFAULT 1,      -- bumped on prose edit
  dismissed_at TEXT,                            -- suggestion the user rejected
  -- The version whose term expansion came back empty, or NULL. An interest with
  -- no terms retrieves nothing and reads as "nothing matched", which is the one
  -- thing rewording cannot fix, so the failure has to be a fact we store rather
  -- than one the reader infers. Self-invalidating: A prose edit bumps `version`
  -- past it, which is also how a retry is asked for.
  expand_failed_version INTEGER,
  created_at   TEXT DEFAULT (datetime('now'))
);

-- Cached term expansion, one row per term. Versioned with the interest, so
-- edited prose re-expands instead of inheriting stale terms.
CREATE TABLE IF NOT EXISTS interest_terms (
  interest_id INTEGER NOT NULL REFERENCES interests(interest_id) ON DELETE CASCADE,
  version     INTEGER NOT NULL,
  term        TEXT NOT NULL,
  PRIMARY KEY (interest_id, version, term)
);

-- One judgment per (interest, message). REJECTS are cached too: Otherwise every
-- run re-judges the same 208 "Claude" candidates. `body_hash` invalidates a
-- verdict when the message is edited (the bridge forwards edits).
CREATE TABLE IF NOT EXISTS interest_hits (
  interest_id INTEGER NOT NULL REFERENCES interests(interest_id) ON DELETE CASCADE,
  msg_id      INTEGER NOT NULL REFERENCES messages(msg_id) ON DELETE CASCADE,
  version     INTEGER NOT NULL,
  verdict     INTEGER NOT NULL,                 -- 1 accept, 0 reject
  reason      TEXT,                             -- judge's subject line for the
                                                -- message, named BEFORE it
                                                -- decided (see _JUDGE_SCHEMA)
  body_hash   TEXT,
  judged_at   TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (interest_id, msg_id, version)
);

-- The feed query: Accepted hits for one interest, newest first.
CREATE INDEX IF NOT EXISTS idx_interest_hits_feed
  ON interest_hits(interest_id, verdict, msg_id);

-- The reader's own verdict on a hit: The ground truth the judge is scored
-- against. Deliberately NOT versioned, unlike interest_hits: A label is a fact
-- about (this interest, this message) and stays true across prose edits, term
-- prunes and prompt changes. Versioning it would wipe the gold set on exactly
-- the changes we built it to measure. `at_version` records where it was given,
-- for debugging only: Never join on it.
CREATE TABLE IF NOT EXISTS interest_feedback (
  interest_id INTEGER NOT NULL REFERENCES interests(interest_id) ON DELETE CASCADE,
  msg_id      INTEGER NOT NULL REFERENCES messages(msg_id) ON DELETE CASCADE,
  label       INTEGER NOT NULL,                -- 1 wanted, 0 not relevant
  -- Why, in the reader's own words. The label says a verdict was wrong. This is
  -- the only thing that says what about it was, which term dragged the message
  -- in, which sense of the word the judge took. Read by `ut interests-score`.
  reason      TEXT,
  at_version  INTEGER,
  created_at  TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (interest_id, msg_id)
);

-- Which languages this archive is written in, so the prompts state shares
-- instead of hardcoding one user's German and English. Recomputed lazily on a
-- one-hour TTL by languages.py, which owns every rule below: What counts as a
-- classifiable message, the share and count gates, and the top-3 cap.
--
-- `gsw` is a flag, not a share: No detector has a Swiss German class (both fold
-- it into German, which is what the shares want), so it is counted separately
-- from spelling markers. Its `msgs` therefore overlaps `de` and its row is
-- excluded from the ranking.
-- Emoji, ranked: What the reaction picker offers instead of WhatsApp's six
-- defaults. Counted from REACTIONS ONLY (never from emoji typed into message
-- text), and only from the last year. Two tiers per emoji, which is what lets
-- the picker hold a fixed number of buttons however few emoji I have used:
--   n / w          how often it is MINE, raw and time-decayed. The picker's
--                  first tier: Everything with w > 0 outranks everything
--                  without.
--   n_all / w_all  how often it appears on any message in the archive, mine
--                  included. Fills the picker under my own.
-- `w` is what ranks. `n` is the same thing undecayed, kept because a bare count
-- is what you want when you are asking the table why something ranks where it
-- does. See emoji_stats.py for the window and the half-life.
-- Derived, never authoritative: emoji_stats.refresh() recounts and REPLACES the
-- table (migrate.py, so every deploy and analyze run), while the send path bumps
-- a single row so an emoji I just picked is ranked before the next recount.
CREATE TABLE IF NOT EXISTS emoji_usage (
  emoji TEXT PRIMARY KEY,
  n     INTEGER NOT NULL,
  n_all INTEGER NOT NULL DEFAULT 0,
  w     REAL NOT NULL DEFAULT 0,
  w_all REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS corpus_languages (
  lang        TEXT PRIMARY KEY,        -- ISO 639-1, or 'gsw' for the Swiss flag
  msgs        INTEGER NOT NULL,        -- classified messages in this language
  share       REAL NOT NULL,           -- of all classified messages
  computed_at TEXT DEFAULT (datetime('now'))
);

-- ------------------------------------------------------------ full-text search --
-- FTS5 over message text + caption for ALL chats (in-scope or not): The one
-- feature out-of-scope chats participate in. No API cost. External-content index
-- (content_rowid = msg_id, which is the messages rowid alias), kept in sync by
-- the triggers below so daily upserts maintain it automatically. Backfill an
-- existing DB with:  INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, caption,
  content='messages',
  content_rowid='msg_id',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text, caption)
  VALUES (new.msg_id, new.text, new.caption);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text, caption)
  VALUES ('delete', old.msg_id, old.text, old.caption);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF text, caption ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text, caption)
  VALUES ('delete', old.msg_id, old.text, old.caption);
  INSERT INTO messages_fts(rowid, text, caption)
  VALUES (new.msg_id, new.text, new.caption);
END;

-- The same for voice transcripts, so a voice message is found by its words as
-- soon as its transcript lands.
CREATE VIRTUAL TABLE IF NOT EXISTS voice_fts USING fts5(
  text, summary,
  content='voice_transcripts',
  content_rowid='msg_id',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS voice_fts_ai AFTER INSERT ON voice_transcripts BEGIN
  INSERT INTO voice_fts(rowid, text, summary)
  VALUES (new.msg_id, new.text, new.summary);
END;
CREATE TRIGGER IF NOT EXISTS voice_fts_ad AFTER DELETE ON voice_transcripts BEGIN
  INSERT INTO voice_fts(voice_fts, rowid, text, summary)
  VALUES ('delete', old.msg_id, old.text, old.summary);
END;
CREATE TRIGGER IF NOT EXISTS voice_fts_au AFTER UPDATE OF text, summary ON voice_transcripts BEGIN
  INSERT INTO voice_fts(voice_fts, rowid, text, summary)
  VALUES ('delete', old.msg_id, old.text, old.summary);
  INSERT INTO voice_fts(rowid, text, summary)
  VALUES (new.msg_id, new.text, new.summary);
END;

-- The same for image descriptions.
CREATE VIRTUAL TABLE IF NOT EXISTS image_fts USING fts5(
  description, text,
  content='image_descriptions',
  content_rowid='msg_id',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS image_fts_ai AFTER INSERT ON image_descriptions BEGIN
  INSERT INTO image_fts(rowid, description, text)
  VALUES (new.msg_id, new.description, new.text);
END;
CREATE TRIGGER IF NOT EXISTS image_fts_ad AFTER DELETE ON image_descriptions BEGIN
  INSERT INTO image_fts(image_fts, rowid, description, text)
  VALUES ('delete', old.msg_id, old.description, old.text);
END;
CREATE TRIGGER IF NOT EXISTS image_fts_au AFTER UPDATE OF description, text ON image_descriptions BEGIN
  INSERT INTO image_fts(image_fts, rowid, description, text)
  VALUES ('delete', old.msg_id, old.description, old.text);
  INSERT INTO image_fts(rowid, description, text)
  VALUES (new.msg_id, new.description, new.text);
END;

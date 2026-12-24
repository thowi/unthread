#!/usr/bin/env python3
"""Bring an existing unthread.db up to the current db/schema.sql.

Idempotent. Mostly additive. It also drops explicitly-retired columns/tables
(_DROP_COLUMNS / _DROP_TABLES: e.g. the 2026-07-07 importance retirement). Never
touches the raw message rows or the costly enrichment (`thread_embeddings`,
`llm_artifacts`, `embedding_cache`). Safe to run repeatedly.

What it does:
  1. Run schema.sql (creates any missing tables/indexes/FTS/triggers, the
     CREATE ... IF NOT EXISTS for existing tables is a no-op, so it does NOT add
     new columns to chats/messages: Those need ALTER).
  2. ALTER-add the Phase-A columns that a pre-existing chats/messages lacks
     (guarded by PRAGMA table_info, so re-runs skip them).
  3. Backfill the FTS index from the messages already in the DB (rows inserted
     before the FTS triggers existed). Triggers keep it in sync from here on.

A freshly ingested DB already has all of this (ingest.py runs schema.sql), so
migrate is only for DBs created before these columns/tables landed.

Usage:
    uv run migrate.py [--db unthread.db]
"""
from __future__ import annotations

import argparse
import os
import sqlite3

import chat_stats
import classify
import emoji_stats
import triage_sql

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")
DEFAULT_DB = os.path.join(HERE, "unthread.db")

# Columns added to already-existing tables. (table, column, DDL type/refs).
_ADD_COLUMNS = [
    ("chats", "n_participants", "INTEGER"),
    # Where an outbound image's bytes are parked until the bridge has sent them.
    # Added before _widen_send_kinds rebuilds the table, so its copy can name
    # them. See db/schema.sql.
    ("wa_send_queue", "media_path", "TEXT"),
    ("wa_send_queue", "media_mime", "TEXT"),
    # The @-mentions a queued message carries, as a JSON array of full JIDs.
    # See db/schema.sql.
    ("wa_send_queue", "mentions", "TEXT"),
    # A scheduled send's release time. See db/schema.sql.
    ("wa_send_queue", "send_at", "INTEGER"),
    ("chats", "n_members", "INTEGER"),
    ("chats", "in_scope", "INTEGER"),
    # WhatsApp's "only admins can send" group setting, from the bridge. Gates
    # threading in scope.py. See db/schema.sql.
    ("chats", "is_announce", "INTEGER DEFAULT 0"),
    ("messages", "thread_id", "INTEGER REFERENCES threads(thread_id)"),
    # Full WhatsApp stanza id (the iOS exporter truncates key_id to 17 chars, too
    # short to address an outbound reply/reaction). Recovered from ChatStorage by
    # repair_stanza_ids.py. wa-web/bridge rows carry it natively. See db/schema.sql.
    ("messages", "stanza_id", "TEXT"),
    # Full author JID for addressing a reply/reaction to a group message (we store
    # sender as a display name). Same recovery path as stanza_id. See db/schema.sql.
    ("messages", "sender_jid", "TEXT"),
    ("thread_embeddings", "content_hash", "TEXT"),
    ("threads", "summary_long", "TEXT"),
    # WhatsApp-native unread (from the wa-web extension). See db/schema.sql.
    ("chats", "wa_unread_count", "INTEGER"),
    ("chats", "wa_marked_unread", "INTEGER DEFAULT 0"),
    ("chats", "wa_unread_synced_at", "INTEGER"),
    ("messages", "wa_unread", "INTEGER DEFAULT 0"),
    # WhatsApp's own per-chat MUTE, from the bridge (bridge/settings.go). Unix
    # SECONDS, with 0 = not muted and -1 = muted forever, matching whatsmeow's
    # store. This is what drives browser notifications. See db/schema.sql.
    ("chats", "wa_muted_until", "INTEGER DEFAULT 0"),
    # WhatsApp's own pin, and a pin made here on its way there. See db/schema.sql.
    ("chats", "wa_pinned", "INTEGER DEFAULT 0"),
    ("chats", "pin_wish", "INTEGER"),
    ("chats", "pin_wish_at", "INTEGER"),
    ("chats", "pin_wish_attempts", "INTEGER NOT NULL DEFAULT 0"),
    # Own the classification instead of inheriting the source's. See classify.py
    # and _reclassify below, which backfills all four over existing rows.
    ("messages", "source", "TEXT"),
    ("messages", "media_kind", "TEXT"),
    ("messages", "media_missing", "INTEGER DEFAULT 0"),
    # Audio/video length in seconds, live path only. See db/schema.sql: It exists
    # for the notification body, and only a live arrival can raise one.
    ("messages", "media_duration", "INTEGER"),
    # The hot listing predicate, named so it can be indexed (ix_msg_vis). VIRTUAL:
    # no row storage, no backfill, instant on a 310k-row table. Must match
    # db/schema.sql verbatim: doctor.py checks it agrees with triage_sql.BODY.
    ("messages", "is_visible",
     "INTEGER GENERATED ALWAYS AS (is_meta = 0 AND (is_media = 1 "
     "OR COALESCE(NULLIF(TRIM(text), ''), NULLIF(TRIM(caption), '')) "
     "IS NOT NULL)) VIRTUAL"),
    # Lets a pipeline_steps row show what the interests pass judged. Without it
    # that run moves none of the tracked counts and reads as a no-op.
    ("pipeline_steps", "interest_hits", "INTEGER"),
    # ...and how much of that the reader actually sees. Backfills as NULL on old
    # rows, which prints as a blank delta rather than a fabricated zero.
    ("pipeline_steps", "interest_accepts", "INTEGER"),
    # A term expansion that came back empty, remembered rather than inferred.
    # See db/schema.sql interests.
    ("interests", "expand_failed_version", "INTEGER"),
    # Why a card was marked not relevant, in the reader's own words. See
    # db/schema.sql interest_feedback.
    ("interest_feedback", "reason", "TEXT"),
    # Is this reaction mine? Live path only. Existing rows stay 0. See
    # db/schema.sql reactions.
    ("reactions", "from_me", "INTEGER NOT NULL DEFAULT 0"),
    # emoji_usage shipped counting only my own emoji and gained a second count,
    # the archive-wide one that fills the reaction picker under mine. Left to
    # schema.sql the widening never happens: CREATE TABLE IF NOT EXISTS is a
    # no-op against the table already there. The value here is a placeholder,
    # emoji_stats.refresh() below rewrites every row anyway.
    ("emoji_usage", "n_all", "INTEGER NOT NULL DEFAULT 0"),
    # …and again when the ranking gained time decay. Same story as n_all: The
    # values here are placeholders, refresh() rewrites every row below.
    ("emoji_usage", "w", "REAL NOT NULL DEFAULT 0"),
    ("emoji_usage", "w_all", "REAL NOT NULL DEFAULT 0"),
    # The two ts the chat row may show, preview and sort by. chat_stats.rebuild()
    # below fills them, so no backfill here. See chat_stats.shown_ts_sql.
    ("chat_stats", "feed_ts", "INTEGER"),
    ("chat_stats", "open_ts", "INTEGER"),
    # When a feedback note was built or rejected. NULL = still open. It replaced
    # a DELETE, which freed the note's id for the next one. See db/schema.sql.
    ("app_feedback", "done_at", "INTEGER"),
    # The Origin a browser subscribed from, so a domain move's stale rows can be
    # told apart. Existing rows stay NULL. See db/schema.sql push_subscriptions.
    ("push_subscriptions", "origin", "TEXT"),
]

# Retired columns/tables to DROP if a pre-existing DB still has them (the inverse
# of _ADD_COLUMNS). Kept explicit + guarded so migrate stays idempotent. The
# importance stack was retired 2026-07-07. Dropping is safe because nothing reads
# it and the raw messages it scored are untouched.
_DROP_COLUMNS = [
    ("threads", "importance"),
    ("threads", "n_important"),
    ("threads", "importance_reasons"),
    # The interests feed read-watermark, retired 2026-08-06. This app tracks
    # archived, not viewed, and a "new" badge that cleared on merely opening the
    # page was the only place that claimed otherwise.
    ("interests", "seen_ts"),
]
# `embeddings` = the retired per-message vector table (superseded by
# `thread_embeddings`). Dropping it reclaims ~0.45 GB from a pre-existing DB.
# Nothing reads it anymore (embed.py was deleted). `importance` was retired
# 2026-07-07.
#
# The four watermark tables are the pre-message_triage archive/snooze model,
# retired 2026-07-30 when triage became a mark on each MESSAGE. They were kept
# unread for one release as a fallback and their marks are long since converted.
# What remains is a second, silently diverging answer to "is this hidden?".
#
# Every drop is guarded by existence, so migrate stays idempotent.
_DROP_TABLES = [
    "importance", "embeddings",
    "thread_read_state", "chat_read_state", "thread_snooze", "chat_snooze",
]

# Indexes superseded by a wider one. ix_msg_chat(chat_id) is a strict prefix of
# ix_msg_chat_ts(chat_id, ts), so it can answer nothing the wider one can't.
# ix_msg_from(from_me) indexes two distinct values across 310k rows, so no
# planner will ever select on it. Both only cost writes. Guarded by existence.
_DROP_INDEXES = ["ix_msg_chat", "ix_msg_from"]

# Indexes that kept their NAME but changed their columns. `CREATE INDEX IF NOT
# EXISTS` is a no-op against the old one, so it has to go before schema.sql runs
# rather than after, unlike _DROP_INDEXES above.
_REBUILD_INDEXES = {
    # Gained a trailing thread_id so chat_stats' recompute can ask whether a
    # message is in a muted thread without leaving the index. See chat_stats.py.
    "ix_msg_vis": ("chat_id", "is_visible", "from_me", "ts", "thread_id"),
}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    """Every column name, INCLUDING generated ones.

    table_xinfo, not table_info: table_info omits generated columns, so a second
    migrate would not see messages.is_visible and would try to ALTER it in again
    - and analyze.sh runs migrate on every sync, so that breaks the pipeline on
    the run after the one that added it."""
    return {r[1] for r in conn.execute(f"PRAGMA table_xinfo({table})")}


_LABEL_CHARS = 48   # what the retired truncation fallback cut the prose to


def _nameless_interests(conn: sqlite3.Connection) -> int:
    """`interests.label` becomes nullable, and truncated titles become NULL.

    An interest is named by the model, never typed (decision 28). When that call
    failed the server used to store the description cut to 48 chars, which reads
    as half a sentence and makes the card hide its own description as a
    duplicate. Absent is the honest state, and the server re-names lazily on the
    next read, so this both relaxes the constraint and clears the damage.

    Rebuilds the table because SQLite cannot drop a NOT NULL in place. The DDL is
    repeated from db/schema.sql rather than re-running it mid-migration: This has
    to be one atomic statement group, and a half-applied rebuild leaves no
    `interests` table at all. 24 rows, so the copy is free. Children are matched
    by interest_id, which the copy preserves, and foreign_keys is off for the
    DROP so the ON DELETE CASCADE does not take every verdict with it."""
    info = conn.execute("PRAGMA table_info(interests)").fetchall()
    if not any(r[1] == "label" and r[3] for r in info):   # r[3] = notnull
        return 0
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript("""
        BEGIN;
        CREATE TABLE interests_new (
          interest_id  INTEGER PRIMARY KEY,
          label        TEXT,
          description  TEXT,
          source       TEXT NOT NULL DEFAULT 'user',
          subscribed   INTEGER NOT NULL DEFAULT 0,
          version      INTEGER NOT NULL DEFAULT 1,
          dismissed_at TEXT,
          expand_failed_version INTEGER,
          created_at   TEXT DEFAULT (datetime('now'))
        );
        INSERT INTO interests_new SELECT interest_id, label, description, source,
               subscribed, version, dismissed_at, expand_failed_version,
               created_at FROM interests;
        DROP TABLE interests;
        ALTER TABLE interests_new RENAME TO interests;
        COMMIT;""")
    conn.execute("PRAGMA foreign_keys = ON")
    # Same test the retired interests.looks_derived() applied: The title IS the
    # description, either whole or cut at a word boundary with an ellipsis.
    # substr rather than LIKE so a '%' or '_' in the prose cannot match wildly.
    prose = "replace(description, char(10), ' ')"
    cur = conn.execute(
        f"""UPDATE interests SET label = NULL
            WHERE description IS NOT NULL AND label IS NOT NULL AND (
              (substr(label, -1) = '…'
               AND substr({prose}, 1, length(label) - 1)
                   = substr(label, 1, length(label) - 1))
              OR label = rtrim({prose}, '.'))""")
    return cur.rowcount


# The queue's columns, named rather than `SELECT *`, so the rebuild below is
# indifferent to what order ALTER TABLE happened to append the newer ones in.
_SEND_QUEUE_COLS = (
    "action_id, chat_id, kind, body, target_stanza_id, target_participant, "
    "target_from_me, target_body, media_path, media_mime, mentions, send_at, "
    "status, attempts, detail, created_at, updated_at")


def _widen_send_kinds(conn: sqlite3.Connection) -> int:
    """Let `wa_send_queue.kind` also be 'edit' and 'image'.

    A CHECK constraint is part of the table's DDL, so SQLite cannot relax it in
    place, the table has to be rebuilt. Cheap: The queue is drained by the
    bridge within seconds, so it holds a handful of rows at most. Returns 1 when
    it rebuilt, 0 when the constraint already allowed both.

    Runs AFTER the ALTER TABLE pass, so media_path/media_mime are on the old
    table by the time the copy names them."""
    sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='wa_send_queue'"
    ).fetchone()
    if not sql or ("'edit'" in sql[0] and "'image'" in sql[0]):
        return 0
    conn.executescript(f"""
        BEGIN;
        CREATE TABLE wa_send_queue_new (
          action_id          TEXT PRIMARY KEY,
          chat_id            TEXT NOT NULL,
          kind               TEXT NOT NULL
                             CHECK (kind IN ('text','reply','react','edit','image')),
          body               TEXT NOT NULL,
          target_stanza_id   TEXT,
          target_participant TEXT,
          target_from_me     INTEGER,
          target_body        TEXT,
          media_path         TEXT,
          media_mime         TEXT,
          mentions           TEXT,
          send_at            INTEGER,
          status             TEXT NOT NULL DEFAULT 'pending',
          attempts           INTEGER NOT NULL DEFAULT 0,
          detail             TEXT,
          created_at         INTEGER NOT NULL DEFAULT (strftime('%s','now')),
          updated_at         INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        );
        INSERT INTO wa_send_queue_new ({_SEND_QUEUE_COLS})
             SELECT {_SEND_QUEUE_COLS} FROM wa_send_queue;
        DROP TABLE wa_send_queue;
        ALTER TABLE wa_send_queue_new RENAME TO wa_send_queue;
        CREATE INDEX IF NOT EXISTS ix_send_pending
            ON wa_send_queue(created_at) WHERE status = 'pending';
        COMMIT;""")
    return 1


def _backfill_source(conn: sqlite3.Connection) -> int:
    """Label pre-existing rows with the pipeline that created them. The msg_id
    sign is an exact record of it: A positive id IS the iOS ChatStorage Z_PK,
    while wa-web/bridge rows that existed in no backup got a synthetic negative
    id (see ingest.py). A bridge message that deduped onto a backup row keeps the
    Z_PK, and 'ios' is the right label for it: That row's message_type came from
    the exporter."""
    return conn.execute(
        "UPDATE messages SET source = CASE WHEN msg_id < 0 THEN ? ELSE ? END "
        "WHERE source IS NULL",
        (classify.SOURCE_WA_WEB, classify.SOURCE_IOS)).rowcount


def _reclassify(conn: sqlite3.Connection) -> int:
    """Re-derive is_meta/is_media/media_kind/media_missing over every row, by
    replaying exactly what ingest.py would decide today (classify.py).

    Rows written before classify.py existed copied the exporter's `meta` bool
    verbatim, which left thousands of system events looking like conversation and
    thousands of fileless photos/videos looking like nothing at all. This is the
    one-time correction, and it re-runs harmlessly whenever the rules change.

    Idempotent: The source's "did it ship a file" bit is reconstructed as
    `is_media AND NOT media_missing`, so a row already marked media-missing
    reclassifies to media-missing again instead of flip-flopping."""
    rows = conn.execute(
        "SELECT msg_id, source, message_type, is_meta, is_media, media_kind, "
        "       media_missing, mime, text, caption FROM messages").fetchall()
    updates = []
    for (msg_id, source, mtype, is_meta, is_media, kind, missing, mime, text,
         caption) in rows:
        has_file = bool(is_media) and not missing
        m = {"message_type": mtype, "mime": mime, "meta": bool(is_meta)}
        c = classify.classify(source or classify.SOURCE_IOS, m,
                              classify.has_body(text, caption), has_file)
        now = (int(c.is_meta), int(c.is_media), c.media_kind, int(c.media_missing))
        if now != (int(bool(is_meta)), int(bool(is_media)), kind,
                   int(bool(missing))):
            updates.append((*now, msg_id))
    conn.executemany(
        "UPDATE messages SET is_meta=?, is_media=?, media_kind=?, media_missing=? "
        "WHERE msg_id=?", updates)
    return len(updates)


def _drop_placeholders(conn: sqlite3.Connection, field: str) -> int:
    """Delete the "Unsupported message (<field>)" rows the bridge wrote before it
    learned to handle that field. albumMessage (#32): The pictures came as their
    own rows, so each header only added a line. secretEncryptedMessage: Encrypted
    edits, which the bridge now decrypts. The old payloads were never stored, so
    the edited messages keep their first text. reactions is the one child table
    without ON DELETE CASCADE."""
    ids = [(r[0],) for r in conn.execute(
        "SELECT msg_id FROM messages WHERE source = 'wa-web' AND text = ?",
        (f"Unsupported message ({field}). Open WhatsApp to see it.",))]
    conn.executemany("DELETE FROM reactions WHERE msg_id = ?", ids)
    conn.executemany("DELETE FROM messages WHERE msg_id = ?", ids)
    return len(ids)


# When the bridge stored WhatsApp's media copies as messages: From the change that
# opened wrapped messages (2026-11-16) to the fix (2026-12-26 at the latest).
_MEDIA_COPIES = ("2026-11-16", "2026-12-26")


def _merge_media_copies(conn: sqlite3.Connection) -> int:
    """Delete the HD copies and live-photo clips that were stored as their own
    messages (feedback #41). The first photo stays and takes over the HD bytes.

    The link to the first photo was never stored. An equal caption within 5
    seconds stands in for it: WhatsApp repeats the caption on a copy, but not on
    the pictures of an album. Copies without a caption look like an album and
    stay."""
    pairs = conn.execute(
        """SELECT a.msg_id, b.msg_id, a.media_kind = 'image' AND b.media_kind = 'image'
           FROM messages a JOIN messages b
             ON b.chat_id = a.chat_id AND b.from_me = a.from_me
            AND b.sender_jid IS a.sender_jid AND b.caption = a.caption
            AND ((b.media_kind = a.media_kind AND b.ts BETWEEN a.ts AND a.ts + 5
                  -- Live ids count down, so the later one is smaller.
                  AND (b.ts > a.ts OR b.msg_id < a.msg_id))
                 OR (a.media_kind = 'image' AND b.media_kind = 'video'
                     AND b.ts BETWEEN a.ts - 5 AND a.ts + 5))
           WHERE a.source = 'wa-web' AND b.source = 'wa-web'
             AND a.media_kind IN ('image', 'video') AND TRIM(a.caption) <> ''
             AND a.ts BETWEEN strftime('%s', ?) AND strftime('%s', ?)
           ORDER BY b.ts""", _MEDIA_COPIES).fetchall()
    copies = {copy for _first, copy, _hd in pairs}
    for first, copy, is_hd in pairs:
        if is_hd and first not in copies and conn.execute(
                "SELECT 1 FROM media_cache WHERE msg_id = ?", (copy,)).fetchone():
            conn.execute("DELETE FROM media_cache WHERE msg_id = ?", (first,))
            conn.execute("UPDATE media_cache SET msg_id = ? WHERE msg_id = ?", (first, copy))
    ids = [(c,) for c in copies]
    conn.executemany("DELETE FROM reactions WHERE msg_id = ?", ids)
    conn.executemany("DELETE FROM messages WHERE msg_id = ?", ids)
    return len(ids)


def _sweep_threads(conn: sqlite3.Connection) -> tuple[int, int]:
    """Undo the threading of messages that turned out to be system events, then
    drop the threads left holding nothing. Returns (detached, deleted).

    thread.py only ever threads `is_meta = 0`, so a row _reclassify just
    corrected should never have been in a thread, and a thread whose every
    message was one of those is a ghost: The chat card counted it, the thread
    list refused to return it, so the chat appeared and drilled straight back
    out. Same operation thread.py's own orphan sweep performs on every run
    (enrichment children first: thread_embeddings/thread_topics have no ON
    DELETE CASCADE), just applied now rather than at the next refine."""
    detached = conn.execute(
        "UPDATE messages SET thread_id = NULL "
        "WHERE is_meta = 1 AND thread_id IS NOT NULL").rowcount
    orphans = [r[0] for r in conn.execute(
        "SELECT thread_id FROM threads WHERE thread_id NOT IN "
        "(SELECT thread_id FROM messages WHERE thread_id IS NOT NULL)")]
    if orphans:
        params = [(t,) for t in orphans]
        conn.executemany("DELETE FROM thread_embeddings WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM thread_topics WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM threads WHERE thread_id = ?", params)
    return detached, len(orphans)


def _carry_writeback_ledger(conn: sqlite3.Connection) -> int:
    """Keep the WhatsApp read-state write-back fire-once across the re-key.

    wa_state_sync is a fire-once ledger keyed by (chat_id, action, event_ts), and
    event_ts used to be the watermark the archive set: It is now the archive
    gesture. Every chat archived before the migration therefore looks like a fresh
    triage under its new key, and re-pushes a 'read' that already ran. That is ~200
    redundant app-state writes against the live WhatsApp account, which is exactly
    the traffic the bridge is meant to keep to a minimum.

    So record a terminal row under the new key for any chat whose 'read' already
    ran (or terminally failed) under an old one. INSERT OR IGNORE, so a key that
    has already fired keeps its real result, and re-running is a no-op."""
    return conn.execute(
        f"""INSERT OR IGNORE INTO wa_state_sync
              (chat_id, action, event_ts, status, attempts, detail)
            SELECT c.chat_id, 'read',
                   {triage_sql.archived_at_sql("chat_id", "c")}, 'stale', 0,
                   'superseded: read already applied under the pre-triage key'
            FROM chats c
            WHERE {triage_sql.archived_at_sql("chat_id", "c")} IS NOT NULL
              AND EXISTS (SELECT 1 FROM wa_state_sync w
                          WHERE w.chat_id = c.chat_id AND w.action = 'read')""",
    ).rowcount


# Cutoff for the one-shot un-park below: 2026-07-31 00:00 UTC, just after the fix
# shipped. Dated on purpose: This repairs ONE known incident, and a row parked
# later is a real failure that must stay parked.
_APPSTATE_INCIDENT_BEFORE = 1785456000


def _unpark_appstate_writeback(conn: sqlite3.Connection) -> int:
    """Re-arm the read-state actions that gave up during the app-state outage.

    Between 2026-07-26 and 2026-07-30 our copy of WhatsApp's `regular_low` app
    state diverged from the server's, so every mark-read was rejected with a 409.
    wa_state_sync counts an error as an attempt and parks a row at five, which
    turned a four-day account-wide outage into 150 chats permanently unmarked,
    attempts are meant to bound a per-chat fault, not a global one.

    The bridge no longer acks a divergence at all (see bridge/mark.go
    appStateDesynced), so no future row can be parked this way. Reset the ones
    already lost: The detail is unmistakable and the cutoff keeps it one-shot."""
    return conn.execute(
        "UPDATE wa_state_sync SET status = 'error', attempts = 0, "
        "  detail = detail || ' [un-parked: app-state desync, see migrate.py]' "
        "WHERE status = 'gave_up' AND updated_at < ? "
        "  AND detail LIKE '%error updating app state%'",
        (_APPSTATE_INCIDENT_BEFORE,)).rowcount


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    # 1. Add missing columns FIRST (idempotent via table_info guard). schema.sql
    #    creates an index on messages.thread_id, so the column must exist before
    #    step 2 runs. A forward FK ref to threads (not yet created) is fine in
    #    SQLite: It's resolved at insert time, not at ALTER time.
    added = []
    for table, col, decl in _ADD_COLUMNS:
        if col not in _cols(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            added.append(f"{table}.{col}")
    conn.commit()

    # 1b. Drop retired columns/tables (idempotent: Guarded by existence). SQLite
    #     >= 3.35 supports ALTER TABLE ... DROP COLUMN.
    dropped = []
    for table, col in _DROP_COLUMNS:
        if col in _cols(conn, table):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
            dropped.append(f"{table}.{col}")
    for table in _DROP_TABLES:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone():
            conn.execute(f"DROP TABLE {table}")
            dropped.append(f"table:{table}")
    conn.commit()

    # 1c. Relax interests.label to nullable and clear the truncated titles the
    #     retired fallback wrote. No-op once applied, and on a DB new enough that
    #     schema.sql created the table already nullable.
    unnamed = _nameless_interests(conn)
    conn.commit()

    # 1d. Widen wa_send_queue.kind to allow 'edit'. Before step 2, which would
    #     leave the old CHECK in place (CREATE TABLE IF NOT EXISTS is a no-op on
    #     an existing table, constraints included).
    resent = _widen_send_kinds(conn)
    conn.commit()

    # 1c. Drop any index whose columns changed under the same name, so step 2
    #     can rebuild it. BEFORE step 2, unlike step 2a: `IF NOT EXISTS` would
    #     otherwise leave the old shape in place and say nothing.
    for idx, want in _REBUILD_INDEXES.items():
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (idx,)).fetchone() and tuple(
                r[2] for r in conn.execute(f"PRAGMA index_info({idx})")) != want:
            conn.execute(f"DROP INDEX {idx}")
            dropped.append(f"index:{idx} (rebuilt wider)")
    conn.commit()

    # 2. Create any missing tables / indexes / FTS vtable / triggers. Existing
    #    tables are left as-is (CREATE ... IF NOT EXISTS is a no-op for them).
    with open(SCHEMA) as f:
        conn.executescript(f.read())

    # 2a. Drop indexes the schema above just superseded. After step 2, never
    #     before: The replacement has to exist first.
    for idx in _DROP_INDEXES:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (idx,)).fetchone():
            conn.execute(f"DROP INDEX {idx}")
            dropped.append(f"index:{idx}")
    conn.commit()

    # 2b. Seed the content-addressed embedding_cache from any thread_embeddings
    #     already computed, so an existing DB gets the cache for free (no API),
    #     future refines then recover unchanged vectors from here. INSERT OR
    #     IGNORE keeps it idempotent.
    seeded = conn.execute(
        """INSERT OR IGNORE INTO embedding_cache (content_hash, model, dim, vector)
           SELECT content_hash, model, dim, vector FROM thread_embeddings
           WHERE content_hash IS NOT NULL""").rowcount
    conn.commit()

    # 2c. Strip base64 image thumbnails mis-stored in messages.text. Some system/
    #     newsletter messages (e.g. from 0@s.whatsapp.net "New feature" cards) carry
    #     a base64-encoded image in the text slot and the real text in `caption`.
    #     Shown verbatim they render as an unreadable string. NULL the blob so the
    #     caption becomes the body. Matched by image magic (JPEG/PNG/GIF/WebP base64
    #     prefixes) → no false positives on real text. Idempotent (won't re-match).
    #     The FTS update trigger keeps the index in sync. ingest.py prevents new ones.
    img_globs = ["/9j/*", "iVBORw0KGgo*", "R0lGOD*", "UklGR*"]
    blob_cond = " OR ".join(f"text GLOB '{g}'" for g in img_globs)
    stripped = conn.execute(
        f"UPDATE messages SET text = NULL "
        f"WHERE is_media = 0 AND text IS NOT NULL AND ({blob_cond})").rowcount
    conn.commit()

    # 2d. Own the message classification: Label each row with the pipeline that
    #     wrote it, then replay classify.py over all of them. Corrects rows that
    #     inherited the exporter's `meta` flag (system events threaded as
    #     conversation) and rows whose media the backup described but never
    #     shipped (photos/videos that rendered as nothing at all).
    sourced = _backfill_source(conn)
    reclassified = _reclassify(conn)
    albums = _drop_placeholders(conn, "albumMessage")
    secrets = _drop_placeholders(conn, "secretEncryptedMessage")
    copies = _merge_media_copies(conn)
    detached, swept = _sweep_threads(conn)
    conn.commit()

    t_ledger = _carry_writeback_ledger(conn)
    t_unparked = _unpark_appstate_writeback(conn)
    conn.commit()

    # 3. Backfill FTS if it's out of sync with messages (0 on first migrate, the
    #    triggers only cover rows written after they were created). 'rebuild'
    #    reconstructs the index from the content table: Safe and idempotent.
    #    NB: COUNT(*) FROM messages_fts proxies to the *content* table (always ==
    #    n_msgs), so it can't tell us if the index is populated: Use the
    #    docsize shadow table, which holds one row per actually-indexed document.
    n_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    n_fts = conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
    rebuilt = False
    if n_fts != n_msgs:
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.commit()
        rebuilt = True
    n_voice = conn.execute("SELECT COUNT(*) FROM voice_transcripts").fetchone()[0]
    n_voice_fts = conn.execute("SELECT COUNT(*) FROM voice_fts_docsize").fetchone()[0]
    if n_voice_fts != n_voice:
        conn.execute("INSERT INTO voice_fts(voice_fts) VALUES('rebuild')")
        conn.commit()
    n_image = conn.execute("SELECT COUNT(*) FROM image_descriptions").fetchone()[0]
    n_image_fts = conn.execute("SELECT COUNT(*) FROM image_fts_docsize").fetchone()[0]
    if n_image_fts != n_image:
        conn.execute("INSERT INTO image_fts(image_fts) VALUES('rebuild')")
        conn.commit()

    # 4. Refresh the planner statistics. Without sqlite_stat1 SQLite plans from
    #    hardcoded heuristics, which on this corpus picked a plain chat_id scan
    #    over the far more selective ix_msg_vis (chat list 2901ms vs 2194ms with
    #    stats). Only when something actually changed, or when the table has
    #    never been built: analyze.sh runs migrate on every wa-web sync, and a
    #    full ANALYZE is ~1.4s that a no-op migrate should not spend.
    #    `PRAGMA optimize` at the end of refine.sh keeps them current after that.
    # 3b. Rebuild the derived chat stats from scratch. Unconditional: schema.sql
    #     above may have just re-created the tables/triggers, and step 2d
    #     reclassified rows behind them. 218ms. See chat_stats.py.
    n_stats = chat_stats.rebuild(conn)

    # 3c. Re-rank my own emoji for the reaction picker. Here because analyze.sh
    #     runs migrate on every sync, so a batch of newly ingested messages is
    #     counted without a step of its own. ~1s. See emoji_stats.py.
    n_emoji = emoji_stats.refresh(conn)

    analyzed = False
    if added or dropped or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
    ).fetchone():
        conn.execute("ANALYZE")
        conn.commit()
        analyzed = True

    conn.close()

    print(f"migrate: db={args.db}")
    print(f"  columns added: {', '.join(added) if added else '(none, up to date)'}")
    print(f"  dropped: {', '.join(dropped) if dropped else '(none)'}")
    print(f"  embedding_cache seeded: {seeded} vector(s)")
    print(f"  base64-text messages stripped: {stripped}")
    print(f"  source labelled: {sourced} message(s)")
    print(f"  reclassified: {reclassified} message(s)")
    print(f"  album placeholders dropped: {albums}")
    print(f"  secret edit placeholders dropped: {secrets}")
    print(f"  media copies merged: {copies}")
    print(f"  unthreaded system messages: {detached}; empty threads swept: {swept}")
    print(f"  write-back re-fires suppressed: {t_ledger} chat(s)")
    print(f"  write-back un-parked (app-state desync): {t_unparked} action(s)")
    print(f"  truncated interest titles cleared: {unnamed} (re-named on read)")
    print(f"  send queue kinds: {'widened for edit + image' if resent else 'already ok'}")
    print(f"  fts: {'rebuilt' if rebuilt else 'in sync'} "
          f"({n_msgs} messages, was {n_fts} indexed)")
    print(f"  voice fts: {n_voice} transcript(s), was {n_voice_fts} indexed")
    print(f"  image fts: {n_image} description(s), was {n_image_fts} indexed")
    print(f"  chat_stats rebuilt: {n_stats} chat(s)")
    print(f"  emoji ranked: {n_emoji} distinct")
    print(f"  planner stats: {'ANALYZE run' if analyzed else 'unchanged'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

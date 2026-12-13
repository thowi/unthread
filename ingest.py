#!/usr/bin/env python3
"""Ingest WhatsApp history JSON into unthread.db.

Idempotent and upsert-only (never deletes), so re-running on each daily export
just adds new messages and keeps ones later deleted on the phone.

Two sources, same DB and schema:

- ``--source-type ios`` (default): Whatsapp-chat-exporter JSON, keyed by the iOS
  ChatStorage Z_PK, which is globally unique, so it is the ``msg_id`` primary key.
- ``--source-type wa-web``: Payloads scraped from WhatsApp Web / the bridge (no
  Z_PK). Messages are deduped on the source-independent identity
  ``(chat_id, from_me, canon(key_id))`` (the WhatsApp stanza id). Genuinely new ones
  get a synthetic negative ``msg_id`` that can never collide with a real (positive)
  Z_PK.

``canon(key_id)`` truncates to the first ``_KEY_CANON_LEN`` chars because the iOS
export stores the stanza id truncated (e.g. ``3A517799BBFFC4D19``) while the
bridge carries it full (``3A517799BBFFC4D1985F``). Comparing raw would make
the same message from two sources look distinct and duplicate it. The 17-char
prefix is the common form (~68 bits: Unique per (chat_id, from_me)).

The FULL stanza id (needed to address an outbound reply/reaction) is kept
separately in ``messages.stanza_id``: wa-web/bridge rows set it here from their
native full ``key_id``. iOS rows leave it NULL and repair_stanza_ids.py recovers
it from ``ChatStorage.ZSTANZAID`` (which the exporter truncated). ``key_id`` stays
the canonical 17-char dedup/reply-match key and is never widened.

Neither source's own idea of "what this message is" is stored as-is: the row's
``source`` is recorded (the two sources' ``message_type`` enums disagree, so the
int only means something next to it) and ``is_meta``/``is_media`` are derived by
classify.py. See its docstring for why the exporter's ``meta`` flag can't be
trusted in either direction.

Usage:
    python3 ingest.py [--source DIR] [--db unthread.db] [--source-type ios|wa-web]
                      [--changed-out PATH]

--changed-out writes the JSON list of chat_ids with at least one new or changed
message row, so a caller can re-thread only those. --source defaults to the Drive export dir produced by backup_and_extract.sh.
Stdlib only: No `uv sync` needed.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

import classify as classify_mod
from classify import classify

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")
# Default per-chat JSON dir = <MEDIA_ROOT>/result. Mirrors config.MEDIA_ROOT's
# env logic (kept inline so ingest.py stays stdlib-only, no config import) so it
# honors UNTHREAD_MEDIA_ROOT: On the VPS the uploader lands JSON under
# /var/lib/unthread/media-source/result, not the Mac's ~/My Drive path. Without
# this, `analyze.sh`/`unthread-maint analyze` (which run ingest.py with no
# --source) looked in the wrong dir and found "no JSON files".
DEFAULT_SOURCE = os.path.join(
    os.path.expanduser(os.environ.get("UNTHREAD_MEDIA_ROOT",
                                      "~/My Drive/Backup/WhatsApp")),
    "result",
)
DEFAULT_DB = os.path.join(HERE, "unthread.db")


# Base64 image magic (JPEG/PNG/GIF/WebP). Some system/newsletter messages arrive
# with a base64 image thumbnail in the text `data` slot and the real text in
# `caption`. Stored verbatim the text renders as an unreadable string. Detect the
# blob by its magic prefix (precise: No false positives on real text) and drop
# it so the caption becomes the body. Mirrors migrate.py's one-time cleanup.
_B64_IMAGE_PREFIXES = ("/9j/", "iVBORw0KGgo", "R0lGOD", "UklGR")


def _is_b64_image(s: str | None) -> bool:
    return bool(s) and s.startswith(_B64_IMAGE_PREFIXES)


def _hash(text: str | None, caption: str | None) -> str:
    h = hashlib.sha256()
    h.update((text or "").encode())
    h.update(b"\x00")
    h.update((caption or "").encode())
    return h.hexdigest()[:16]


def connect(db_path: str) -> sqlite3.Connection:
    # Mirrors config.DB_BUSY_TIMEOUT_S (duplicated, not imported: This module is
    # deliberately stdlib-only, see the header). Both ends write and a wa-web sync
    # runs this pipeline while the server is serving, so each has to wait for the
    # other rather than fail. 5s (the default) did not cover a re-thread.
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    return conn


def _is_own_number(name: str | None, chat_id: str) -> bool:
    """Is `name` just this chat's own phone number, formatted?

    WhatsApp's history sync reports a 1:1 conversation's name as the formatted
    number ("+41 78 000 00 93") whenever the LINKED DEVICE has no name for it,
    which is normal, since the address book lives on the phone, not on the bridge.
    That is a placeholder, not a name, but it arrives looking like a real one and
    so overwrote 80 chats' actual contact names. Reject it here and the read-time
    fallback (server.py _chat_name_sql) resolves the contact instead."""
    if not name:
        return False
    digits = "".join(c for c in name if c.isdigit())
    return bool(digits) and digits == chat_id.split("@", 1)[0]


def upsert_chat(conn: sqlite3.Connection, chat_id: str, chat: dict, now: str) -> None:
    name = chat.get("name")
    if _is_own_number(name, chat_id):
        name = None
    conn.execute(
        """
        INSERT INTO chats (chat_id, name, chat_type, status, media_base, last_ingest)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            -- Keep the existing name when the incoming one is empty/null: live
            -- bridge messages carry no chat name (only history-sync and phone
            -- backups do), so an unguarded overwrite would wipe a known 1:1 name
            -- to NULL on the next inbound message (→ raw-JID title, "Unknown"
            -- sender) until a backup re-named it. A real new name still wins,
            -- but a formatted own-number placeholder is not one (_is_own_number
            -- has already nulled it out by here).
            name=COALESCE(NULLIF(excluded.name, ''), chats.name),
            chat_type=excluded.chat_type,
            status=excluded.status, media_base=excluded.media_base,
            last_ingest=excluded.last_ingest
        """,
        (chat_id, name, chat.get("type"), chat.get("status"),
         chat.get("media_base"), now),
    )


def upsert_message(conn: sqlite3.Connection, chat_id: str, msg_id: int, m: dict,
                   stanza_id: str | None = None,
                   source: str = classify_mod.SOURCE_IOS) -> bool:
    """Return True if this msg_id was new. `stanza_id` is the FULL WhatsApp stanza
    id when the source carries it (wa-web/bridge). iOS leaves it None: The truncated
    `key_id` is all the exporter gives us, and repair_stanza_ids.py fills stanza_id
    from ChatStorage later. COALESCE on conflict so an iOS re-touch of a wa-web-first
    message never wipes a full id we already have.

    `source` is recorded on the row: `message_type` is the SOURCE's enum, and the
    two sources' enums disagree, so the int is only interpretable alongside it.
    is_meta/is_media are derived here (classify.py), never copied from the payload."""
    # The `data` slot holds the media path when the source shipped a file, and the
    # message text otherwise, so it keys on the file, not on our is_media (which
    # is also true for media whose bytes the backup no longer has, and those rows
    # do carry text).
    has_file = bool(m.get("media"))
    data = m.get("data")
    text = None if has_file else data
    if _is_b64_image(text):  # base64 thumbnail in the text slot → keep the caption
        text = None
    caption = m.get("caption")
    media_path = data if has_file else None
    cls = classify(source, m, classify_mod.has_body(text, caption), has_file)
    row = (
        msg_id, chat_id, m.get("key_id"), stanza_id,
        1 if m.get("from_me") else 0, m.get("sender"), m.get("sender_jid"),
        m.get("timestamp"), m.get("received_timestamp"), m.get("read_timestamp"),
        m.get("message_type"), source,
        int(cls.is_meta), int(cls.is_media), cls.media_kind, int(cls.media_missing),
        text, media_path, m.get("mime"), m.get("duration"), caption,
        1 if m.get("sticker") else 0, m.get("reply"), m.get("quoted_data"),
        _hash(text, caption),
    )
    cur = conn.execute(
        """
        INSERT INTO messages (
            msg_id, chat_id, key_id, stanza_id, from_me, sender, sender_jid, ts,
            received_ts, read_ts, message_type, source, is_meta, is_media,
            media_kind, media_missing, text, media_path,
            mime, media_duration, caption, is_sticker, reply_key_id, quoted_data,
            content_hash
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(msg_id) DO UPDATE SET
            text=excluded.text, caption=excluded.caption,
            media_path=excluded.media_path, mime=excluded.mime,
            reply_key_id=excluded.reply_key_id, quoted_data=excluded.quoted_data,
            stanza_id=COALESCE(excluded.stanza_id, messages.stanza_id),
            sender_jid=COALESCE(excluded.sender_jid, messages.sender_jid),
            -- Only the bridge knows the length, so a later backup re-touch of the
            -- same row carries none: Keep what we have rather than blanking it.
            media_duration=COALESCE(excluded.media_duration, messages.media_duration),
            -- Provenance is set by whoever created the row and never reassigned;
            -- a wa-web re-touch of an iOS row must not relabel its message_type's
            -- vocabulary. The classification itself does follow the new content.
            source=COALESCE(messages.source, excluded.source),
            is_meta=excluded.is_meta, is_media=excluded.is_media,
            media_kind=excluded.media_kind, media_missing=excluded.media_missing,
            content_hash=excluded.content_hash
        WHERE messages.content_hash != excluded.content_hash
           -- a delete's empty tombstone hashes like a captionless image, so a
           -- class change must apply on its own or that image stays visible
           OR messages.is_meta != excluded.is_meta
           -- also let a wa-web re-touch backfill a full id onto a deduped iOS row,
           -- even when the body is byte-identical (so it's not lost until repair).
           OR (excluded.stanza_id IS NOT NULL AND messages.stanza_id IS NULL)
        """,
        row,
    )
    return cur.rowcount > 0 and conn.total_changes > 0


def _syn_id_start(conn: sqlite3.Connection) -> int:
    """Seed for synthetic wa-web msg_ids: Decrement below 0 and any existing
    (previously allocated) negatives, so wa-web rows never collide with a Z_PK."""
    lo = conn.execute("SELECT MIN(msg_id) FROM messages").fetchone()[0]
    return min(0, lo if lo is not None else 0)


# iOS exports the stanza id truncated to 17 chars. The bridge carries it
# full. Dedup on the common 17-char prefix so the same message from either source
# collapses to one row (see the module docstring). Short ids (< 17 chars) are
# unaffected: Substr just returns them whole.
_KEY_CANON_LEN = 17


def _canon_key(key_id: str | None) -> str | None:
    return key_id[:_KEY_CANON_LEN] if key_id else key_id


def resolve_wa_web_msg_id(conn: sqlite3.Connection, chat_id: str, m: dict,
                          syn_state: list[int]) -> int:
    """Map a wa-web message to a msg_id via the (chat_id, from_me, canon(key_id))
    composite: Reuse the existing row if present (dedup vs iOS or a prior sync),
    else allocate the next synthetic negative id. Assumes key_id is present and,
    for the modern era wa-web ever sees, unique per (chat_id, from_me)."""
    key_id = m.get("key_id")
    from_me = 1 if m.get("from_me") else 0
    if key_id:
        row = conn.execute(
            "SELECT msg_id FROM messages WHERE chat_id=? AND from_me=? "
            f"AND substr(key_id,1,{_KEY_CANON_LEN})=?",
            (chat_id, from_me, _canon_key(key_id)),
        ).fetchone()
        if row:
            return row[0]
    syn_state[0] -= 1
    return syn_state[0]


def reconcile_placeholder(conn: sqlite3.Connection, chat_id: str,
                          m: dict) -> tuple | None:
    """Drop any wa-web placeholder (negative msg_id) for this message's composite
    before the authoritative iOS row is inserted, so a phone backfill of a message
    first seen on WhatsApp Web doesn't duplicate it. Only negative ids are ever
    deleted here: Real archive rows and the pre-2016 legacy-collision zone (all
    positive) are never touched. media_cache cascades. Reactions are cleared first.

    Returns the placeholder's triage marks (archived_at, snoozed_until) for the
    caller to re-apply once the real row exists, or None. The delete takes them
    with it (ON DELETE CASCADE), and this is a RE-KEY, not a deletion: The user
    archived that message and it must not come back as unread just because a phone
    backup replaced the row underneath it. See carry_triage."""
    key_id = m.get("key_id")
    if not key_id:
        return None
    from_me = 1 if m.get("from_me") else 0
    negs = conn.execute(
        "SELECT msg_id FROM messages "
        f"WHERE chat_id=? AND from_me=? AND substr(key_id,1,{_KEY_CANON_LEN})=? "
        "AND msg_id<0",
        (chat_id, from_me, _canon_key(key_id)),
    ).fetchall()
    marks = None
    for (neg_id,) in negs:
        row = conn.execute(
            "SELECT archived_at, snoozed_until FROM message_triage WHERE msg_id=?",
            (neg_id,)).fetchone()
        marks = marks or row
        conn.execute("DELETE FROM reactions WHERE msg_id=?", (neg_id,))
        conn.execute("DELETE FROM messages WHERE msg_id=?", (neg_id,))
    return marks


def carry_triage(conn: sqlite3.Connection, msg_id: int, marks: tuple) -> None:
    """Re-apply triage marks onto a row that was just re-keyed (see
    reconcile_placeholder). Never downgrades an existing mark: COALESCE keeps
    whatever the target already carries."""
    archived_at, snoozed_until = marks
    if archived_at is None and snoozed_until is None:
        return
    conn.execute(
        """INSERT INTO message_triage (msg_id, archived_at, snoozed_until)
           VALUES (?, ?, ?)
           ON CONFLICT(msg_id) DO UPDATE SET
             archived_at = COALESCE(message_triage.archived_at, excluded.archived_at),
             snoozed_until = COALESCE(message_triage.snoozed_until,
                                      excluded.snoozed_until)""",
        (msg_id, archived_at, snoozed_until))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=DEFAULT_SOURCE, help="dir of per-chat JSON")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--source-type", choices=("ios", "wa-web"), default="ios",
                    help="ios: message keys are Z_PK (default). "
                         "wa-web: dedup on (chat_id,from_me,key_id), synthetic msg_id.")
    ap.add_argument("--changed-out",
                    help="write the JSON list of chat_ids with a new/changed message")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.source, "*.json")))
    if not files:
        print(f"no JSON files in {args.source}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = connect(args.db)
    started = now
    chats_seen = msgs_seen = msgs_new = 0
    changed_chats: set[str] = set()
    wa_web = args.source_type == "wa-web"
    syn_state = [_syn_id_start(conn)] if wa_web else None
    # iOS ingest only needs to reconcile wa-web placeholders if any exist. Skip the
    # per-message lookup entirely in the common case (no wa-web source in use).
    reconcile = (not wa_web) and bool(
        conn.execute("SELECT EXISTS(SELECT 1 FROM messages WHERE msg_id<0)").fetchone()[0])

    for f in files:
        with open(f) as fh:
            doc = json.load(fh)
        for chat_id, chat in doc.items():
            chats_seen += 1
            upsert_chat(conn, chat_id, chat, now)
            for mid, m in chat.get("messages", {}).items():
                msgs_seen += 1
                carried = None
                if wa_web:
                    msg_id = resolve_wa_web_msg_id(conn, chat_id, m, syn_state)
                    # wa-web/bridge carry the FULL stanza id → keep it as stanza_id.
                    stanza_id = m.get("key_id")
                else:
                    if reconcile:
                        carried = reconcile_placeholder(conn, chat_id, m)
                    msg_id = int(mid)
                    # iOS key_id is truncated. repair_stanza_ids.py recovers the full id.
                    stanza_id = None
                before = conn.total_changes
                upsert_message(conn, chat_id, msg_id, m, stanza_id=stanza_id,
                               source=args.source_type)
                if conn.total_changes > before:
                    msgs_new += 1
                    changed_chats.add(chat_id)
                # Only now does the row exist to hang the re-keyed marks on.
                if carried:
                    carry_triage(conn, msg_id, carried)
        conn.commit()

    conn.execute(
        """INSERT INTO ingest_runs
           (started_at, finished_at, source_dir, chats_seen, messages_seen, messages_new)
           VALUES (?,?,?,?,?,?)""",
        (started, datetime.now(timezone.utc).isoformat(timespec="seconds"),
         args.source, chats_seen, msgs_seen, msgs_new),
    )
    conn.commit()
    conn.close()
    if args.changed_out:
        with open(args.changed_out, "w") as f:
            json.dump(sorted(changed_chats), f)
    print(f"ingested {msgs_seen} messages across {chats_seen} chats "
          f"({msgs_new} new/changed, source={args.source_type}) -> {args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

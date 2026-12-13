#!/usr/bin/env python3
"""Recover the FULL WhatsApp stanza id for iOS messages from ChatStorage.sqlite.

Why this exists
---------------
whatsapp-chat-exporter stores the stanza id **truncated to 17 chars**
(`ios_handler.py`: `key_id=content["ZSTANZAID"][:17]`), so every phone-sourced
row lands with a 17-char `key_id`. That prefix is fine as our dedup / reply-match
key, but it is too short to *address* an outbound reply or reaction on WhatsApp's
servers: A quote/react needs the exact full stanza id.

The full id is right there in the backup: `ChatStorage.sqlite → ZWAMESSAGE.ZSTANZAID`
holds the untruncated value (20 / 22 / 32 chars for the modern era). Because our
`msg_id` for iOS rows *is* the ChatStorage `Z_PK` (see ingest.py), we can recover
it with a plain join and store it in `messages.stanza_id`.

wa-web/bridge rows (negative msg_id) already hold the full id in key_id, so those
are filled by a cheap key_id->stanza_id self-copy (backfill_wa_web): Needed only
for rows ingested before the column existed. New ones get it at ingest.

This is additive, idempotent, and safe:
  - iOS repair touches only positive msg_ids. The wa-web copy only negative ones.
  - only rows whose stanza_id is still NULL are filled (re-runs are no-ops).
  - a prefix guard (`substr(ZSTANZAID,1,17) == key_id`) makes sure we only adopt
    an id that genuinely belongs to this message: Belt-and-suspenders against any
    Z_PK reuse. It also covers legacy short ids (their full == their prefix).

`key_id` is never modified, so dedup (ingest.py) and reply rendering (server.py,
which matches `reply_key_id == key_id`) are untouched.

We also recover **emoji reactions** here (`import_reactions`): They aren't in the
exporter's output either, but sit in `ChatStorage.ZWAMESSAGEINFO.ZRECEIPTINFO` (a
protobuf blob), joined to our rows by the same `Z_PK == msg_id`.

Usage:
    uv run repair_stanza_ids.py [--db unthread.db] [--wa-dir DIR] [--dry-run]

--wa-dir is the VPS directory holding the uploaded ChatStorage.sqlite (same one
contacts.py reads). Without it, the local iOS backup is located via Manifest.db,
mirroring contacts.py. A missing backup/DB exits 0: Recovery is best-effort
enrichment, exactly like contact resolution.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
from pathlib import Path

from config import DEFAULT_DB
from contacts import find_backup, locate_wa_dbs, wa_dbs_from_dir

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("repair_stanza_ids")


def resolve_chatstorage(wa_dir: str | None, backup: str | None) -> Path | None:
    """Locate ChatStorage.sqlite: From --wa-dir (VPS) or the iOS backup (Mac)."""
    if wa_dir:
        d = Path(wa_dir).expanduser()
        if not d.is_dir():
            logger.warning("--wa-dir %s does not exist: Skipping stanza-id repair", d)
            return None
        dbs = wa_dbs_from_dir(d)
    else:
        bk = find_backup(backup)
        if bk is None:
            logger.warning("no iOS backup found: Skipping stanza-id repair")
            return None
        dbs = locate_wa_dbs(bk)
    cs = dbs.get("chatstorage")
    if cs is None:
        logger.warning("no ChatStorage.sqlite available: Skipping stanza-id repair")
    return cs


# --- reactions -------------------------------------------------------------
# Emoji reactions aren't in the exporter's output, but they sit in the backup at
# ChatStorage.ZWAMESSAGEINFO.ZRECEIPTINFO: A protobuf blob (alongside delivery /
# read receipts). Each reaction is field 7, wrapping a record
# {1: Reaction key id, 2: Emoji, 3: Ms timestamp}. WhatsApp doesn't store the
# reactor's identity here, so we recover emoji + timestamp only.


def _uvarint(b: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        x = b[i]; i += 1
        result |= (x & 0x7F) << shift
        if not x & 0x80:
            return result, i
        shift += 7


def _walk(b: bytes):
    """Yield (field_number, value) for a protobuf message: An int for varints, a
    bytes slice for length-delimited fields. Fixed 32/64-bit fields are skipped."""
    i, n = 0, len(b)
    while i < n:
        key, i = _uvarint(b, i)
        field, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _uvarint(b, i); yield field, v
        elif wt == 2:
            ln, i = _uvarint(b, i); yield field, b[i:i + ln]; i += ln
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            return


def reactions_from_blob(blob: bytes) -> list[tuple[str, int | None, str | None]]:
    """(emoji, ts_seconds, reaction_key_id) tuples from a ZRECEIPTINFO blob.
    Best-effort: A truncated / unexpected blob yields nothing."""
    out: list[tuple[str, int | None, str | None]] = []
    try:
        for f, val in _walk(blob):
            if f != 7 or not isinstance(val, (bytes, bytearray)):
                continue
            for wf, wrap in _walk(val):
                if wf != 2 or not isinstance(wrap, (bytes, bytearray)):
                    continue
                rec = dict(_walk(wrap))
                emoji, key, ts = rec.get(2), rec.get(1), rec.get(3)
                if isinstance(emoji, (bytes, bytearray)) and emoji:
                    out.append((
                        emoji.decode("utf-8", "replace"),
                        int(ts) // 1000 if isinstance(ts, int) else None,
                        key.decode("latin1", "replace")
                        if isinstance(key, (bytes, bytearray)) else None))
    except (IndexError, ValueError):
        pass
    return out


def import_reactions(db_path: str, chatstorage: Path, dry_run: bool = False) -> int:
    """Rebuild iOS messages' emoji reactions from the current ChatStorage snapshot.
    The backup is authoritative for every message it has receipt info for, so we
    replace those messages' reactions each run: Reflecting reactions added /
    changed / removed since last time, idempotently. `actor` is the reaction's own
    key id (unique per reaction, so group reactions don't collide on the
    (msg_id, actor) PK). The reactor's name isn't in the backup, so reactions render
    as emoji + count.

    We delete only the msg_ids this snapshot covers (not all positive ids): Live
    reactions the bridge captured (api.ingest ingest_wa_web_reactions, actor = a
    JID) on messages newer than this backup must survive until a later backup
    includes them. Returns rows written."""
    conn = sqlite3.connect(db_path, uri=True)
    try:
        conn.execute("ATTACH DATABASE ? AS cs",
                     (f"file:{chatstorage}?mode=ro&immutable=1",))
        seen: set[int] = set()
        rows: list[tuple[int, str, str, int | None]] = []
        for msg_id, blob in conn.execute(
                "SELECT mi.ZMESSAGE, mi.ZRECEIPTINFO FROM cs.ZWAMESSAGEINFO mi "
                "JOIN messages m ON m.msg_id = mi.ZMESSAGE "
                "WHERE mi.ZRECEIPTINFO IS NOT NULL AND m.msg_id > 0"):
            seen.add(msg_id)
            for emoji, ts, key in reactions_from_blob(blob):
                rows.append((msg_id, key or f"anon:{emoji}", emoji, ts))
        n_msgs = len({r[0] for r in rows})
        if dry_run:
            logger.info("[dry-run] would import %d reaction(s) on %d message(s)",
                        len(rows), n_msgs)
            return len(rows)
        # Which of the reactions we are about to replace were known to be MINE.
        # The backup names no reactor, so a plain replace would quietly drop that
        # and with it the app's "take my reaction back" affordance: Every night,
        # on every message the newest backup covers. Carry it over by emoji: I can
        # only hold one reaction per message, so (msg_id, emoji) identifies it.
        mine = {(m, e) for m, e in conn.execute(
            "SELECT msg_id, emoji FROM reactions WHERE from_me = 1")}
        conn.executemany("DELETE FROM reactions WHERE msg_id = ?",
                         [(m,) for m in seen])
        conn.executemany(
            "INSERT OR IGNORE INTO reactions (msg_id, actor, emoji, ts) "
            "VALUES (?, ?, ?, ?)", rows)
        conn.executemany(
            "UPDATE reactions SET from_me = 1 WHERE msg_id = ? AND emoji = ?",
            [r for r in mine if r[0] in seen])
        conn.commit()
        logger.info("imported %d reaction(s) on %d message(s)", len(rows), n_msgs)
        return len(rows)
    finally:
        conn.close()


def backfill_wa_web(db_path: str, dry_run: bool = False) -> int:
    """wa-web/bridge rows (negative msg_id) already carry the full stanza id in
    key_id. Copy it into stanza_id for any ingested before this column existed. No
    ChatStorage needed. Idempotent (fills only NULLs). Returns rows updated."""
    conn = sqlite3.connect(db_path)
    try:
        where = ("msg_id < 0 AND stanza_id IS NULL AND key_id IS NOT NULL "
                 "AND length(key_id) > 17")
        n = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where}").fetchone()[0]
        if dry_run:
            logger.info("[dry-run] would copy key_id->stanza_id for %d wa-web row(s)", n)
            return n
        conn.execute(f"UPDATE messages SET stanza_id = key_id WHERE {where}")
        conn.commit()
        logger.info("copied key_id->stanza_id for %d wa-web/bridge row(s)", n)
        return n
    finally:
        conn.close()


def repair(db_path: str, chatstorage: Path, dry_run: bool = False) -> int:
    """Fill messages.stanza_id from ChatStorage.ZSTANZAID (iOS rows). Returns rows
    updated."""
    conn = sqlite3.connect(db_path, uri=True)  # uri=True so ATTACH can parse file: URIs
    try:
        # immutable=1: The uploaded ChatStorage never changes under us, read it
        # without taking locks, and strictly read-only.
        conn.execute("ATTACH DATABASE ? AS cs",
                     (f"file:{chatstorage}?mode=ro&immutable=1",))
        # Candidate = iOS row (msg_id > 0) still missing its full id, whose ChatStorage
        # twin's ZSTANZAID starts with the stored (truncated) key_id.
        match = """
            FROM messages
            JOIN cs.ZWAMESSAGE z ON z.Z_PK = messages.msg_id
            WHERE messages.msg_id > 0
              AND messages.stanza_id IS NULL
              AND z.ZSTANZAID IS NOT NULL
              AND substr(z.ZSTANZAID, 1, 17) = messages.key_id
        """
        n = conn.execute(f"SELECT COUNT(*) {match}").fetchone()[0]
        if dry_run:
            logger.info("[dry-run] would fill stanza_id for %d iOS message(s)", n)
            return n
        conn.execute(f"""
            UPDATE messages SET stanza_id = (
                SELECT z.ZSTANZAID FROM cs.ZWAMESSAGE z
                WHERE z.Z_PK = messages.msg_id
                  AND substr(z.ZSTANZAID, 1, 17) = messages.key_id)
            WHERE msg_id > 0
              AND stanza_id IS NULL
              AND EXISTS (
                SELECT 1 FROM cs.ZWAMESSAGE z
                WHERE z.Z_PK = messages.msg_id
                  AND z.ZSTANZAID IS NOT NULL
                  AND substr(z.ZSTANZAID, 1, 17) = messages.key_id)
        """)
        # Author JID for group messages (needed as the reply/reaction participant):
        # ZWAMESSAGE.ZGROUPMEMBER -> ZWAGROUPMEMBER.ZMEMBERJID. Only group rows have a
        # ZGROUPMEMBER. 1:1 / from_me stay NULL (the bridge derives those at send).
        m = conn.execute("""
            UPDATE messages SET sender_jid = (
                SELECT gm.ZMEMBERJID FROM cs.ZWAMESSAGE z
                JOIN cs.ZWAGROUPMEMBER gm ON gm.Z_PK = z.ZGROUPMEMBER
                WHERE z.Z_PK = messages.msg_id)
            WHERE msg_id > 0
              AND sender_jid IS NULL
              AND EXISTS (
                SELECT 1 FROM cs.ZWAMESSAGE z
                JOIN cs.ZWAGROUPMEMBER gm ON gm.Z_PK = z.ZGROUPMEMBER
                WHERE z.Z_PK = messages.msg_id AND gm.ZMEMBERJID IS NOT NULL)
        """).rowcount
        conn.commit()
        logger.info("filled stanza_id for %d + sender_jid for %d iOS message(s)", n, m)
        return n
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--wa-dir", default=None,
                    help="dir holding ChatStorage.sqlite (VPS mode)")
    ap.add_argument("--backup", default=None, help="iOS backup dir (Mac mode)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # wa-web/bridge rows need no ChatStorage: Always do that cheap self-copy.
    backfill_wa_web(args.db, dry_run=args.dry_run)
    # iOS rows are recovered from ChatStorage when it's available (best-effort).
    cs = resolve_chatstorage(args.wa_dir, args.backup)
    if cs is None:
        return 0  # a missing ChatStorage is not an error: iOS repair just waits
    logger.info("reading ChatStorage from %s", cs)
    repair(args.db, cs, dry_run=args.dry_run)
    import_reactions(args.db, cs, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

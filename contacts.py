#!/usr/bin/env python3
"""Resolve WhatsApp sender identifiers to real names from the iPhone backup.

Why this exists
---------------
`messages.sender` is whatever whatsapp-chat-exporter wrote: For group messages
that is a bare **LID** (WhatsApp's privacy identifier, e.g. `66900000002994`) or
a raw phone number, *not* a name. The exporter does not resolve LIDs, so the UI
would otherwise show meaningless digit strings for people you clearly know.

WhatsApp's own databases inside the iPhone backup *do* hold the mapping. This
step reads them and fills the `contacts(jid_key -> name)` table. The server then
resolves a display name with a simple `LEFT JOIN contacts + COALESCE(name,
sender)`. Free, local, deterministic, idempotent: No API, no network.

Sources (all inside the iOS backup, located via Manifest.db):
  ContactsV2.sqlite  ZWAADDRESSBOOKCONTACT  ZLID / ZPHONENUMBER / ZWHATSAPPID
                                            -> ZFULLNAME / ZGIVENNAME   (your
                                            address book: Highest trust)
  ChatStorage.sqlite ZWAGROUPMEMBER         ZMEMBERJID -> ZCONTACTNAME/ZFIRSTNAME
  ChatStorage.sqlite ZWAPROFILEPUSHNAME     ZJID -> ZPUSHNAME (their self-set
                                            WhatsApp name: Fallback)

Priority: Address book > group-member contact name > push name. Keys are stored
as bare digits (the part before `@lid`/`@s.whatsapp.net`) so they compare equal
to `messages.sender`.

Usage:
    uv run contacts.py [--db unthread.db] [--backup DIR] [--dry-run]
    uv run contacts.py --wa-dir DIR        # VPS mode: Read the two WhatsApp DBs
                                           # directly from DIR (no iOS backup)

--backup defaults to the single device folder under ~/Backup/iPhone. If the
backup is missing (e.g. running analysis on a machine without it), this exits 0
without touching the DB: Name resolution is a best-effort enrichment.

--wa-dir is for the VPS, which has no iOS backup to reconstruct the hashed file
layout from: The Mac uploads the two WhatsApp DBs (ChatStorage.sqlite +
ContactsV2.sqlite) into a plain directory and this reads them straight from
there. Same best-effort contract: A missing dir/files exits 0.
"""
from __future__ import annotations

import argparse
import base64
import logging
import os
import sqlite3
import sys
from pathlib import Path

from config import DEFAULT_DB

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("contacts")

DEFAULT_BACKUP_ROOT = Path.home() / "Backup" / "iPhone"

# Manifest.db relativePath -> which WhatsApp DB we want.
_WANTED = {
    "ChatStorage.sqlite": "chatstorage",
    "ContactsV2.sqlite": "contacts",
}

# Priority: Lower number wins (address book is most trustworthy).
_P_ADDRESSBOOK = 1
_P_GROUPMEMBER = 2
_P_PUSHNAME = 3


def _bare(jid: str | None) -> str | None:
    """Reduce a WhatsApp jid to the bare identifier that matches messages.sender."""
    if not jid:
        return None
    return jid.split("@", 1)[0].lstrip("+").strip() or None


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    """Read a protobuf base-128 varint at offset `i`. Return (value, next_i)."""
    val = shift = 0
    while i < len(buf):
        b = buf[i]
        val |= (b & 0x7F) << shift
        i += 1
        if not b & 0x80:
            return val, i
        shift += 7
    raise ValueError("truncated varint")


def decode_lid_name(name: str) -> tuple[bool, str | None]:
    """Recognise (and unpack) the base64 LID protobuf blobs WhatsApp on iOS
    sometimes stores in ZWAGROUPMEMBER.ZCONTACTNAME where a real name should be.

    They look like a name prefixed with '+': e.g. `+EAA=` (empty) or
    `+ChBFTSBhdCBBc3NlbWJseUFJ…` ("EM at AssemblyAI"), and decode to a tiny
    protobuf `{1: optional display string, 2: LID number}`. Stored verbatim they
    are meaningless, and the empty ones (`+EAA=`) collapse hundreds of distinct
    people onto one label. Returns:
      (False, None)   not a LID blob: Caller keeps the name as-is
      (True,  None)   a LID blob with no usable name: Caller drops it
      (True,  <str>)  a LID blob carrying a genuine name: Caller uses it
    """
    if not name.startswith("+"):
        return False, None
    b64 = name[1:]
    try:  # base64 length must be a multiple of 4. Pad the trailing group.
        raw = base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=True)
    except Exception:
        return False, None
    display: str | None = None
    i = 0
    try:
        while i < len(raw):
            tag, i = _read_varint(raw, i)
            field, wire = tag >> 3, tag & 0x7
            if wire == 0:  # varint (the LID number in field 2)
                _, i = _read_varint(raw, i)
            elif wire == 2:  # length-delimited (the display string in field 1)
                ln, i = _read_varint(raw, i)
                chunk, i = raw[i:i + ln], i + ln
                if len(chunk) != ln:
                    return False, None
                if field == 1:
                    display = chunk.decode("utf-8").strip() or None
            else:  # any other wire type → not a shape we produce → real name
                return False, None
    except (ValueError, UnicodeDecodeError):
        return False, None
    return True, display


def sweep_lid_tokens(conn: sqlite3.Connection) -> tuple[int, int]:
    """Heal any LID-blob names already written to `contacts` (idempotent). Rows
    whose blob carries a real name get updated to it. Empty blobs are deleted so
    the sender falls back to its raw id instead of a misleading shared label.
    Returns (updated, deleted)."""
    rows = conn.execute(
        "SELECT jid_key, name FROM contacts WHERE name LIKE '+%'").fetchall()
    upd, dele = [], []
    for key, name in rows:
        is_blob, recovered = decode_lid_name(name)
        if not is_blob:
            continue
        (upd if recovered else dele).append((recovered, key) if recovered else (key,))
    if upd:
        conn.executemany(
            "UPDATE contacts SET name=?, updated_at=datetime('now') WHERE jid_key=?",
            upd)
    if dele:
        conn.executemany("DELETE FROM contacts WHERE jid_key=?", dele)
    return len(upd), len(dele)


def find_backup(backup: str | None) -> Path | None:
    """Resolve the iOS backup directory (contains Manifest.db)."""
    if backup:
        p = Path(backup).expanduser()
        return p if (p / "Manifest.db").exists() else None
    if not DEFAULT_BACKUP_ROOT.exists():
        return None
    # Newest device folder that actually has a manifest.
    candidates = [d for d in DEFAULT_BACKUP_ROOT.iterdir()
                  if (d / "Manifest.db").exists()]
    if not candidates:
        return None
    return max(candidates, key=lambda d: (d / "Manifest.db").stat().st_mtime)


def wa_dbs_from_dir(wa_dir: Path) -> dict[str, Path]:
    """Map the two WhatsApp DBs from a plain directory (VPS mode). Filenames are
    the standard exporter/backup names. Missing ones are simply skipped."""
    out: dict[str, Path] = {}
    cs = wa_dir / "ChatStorage.sqlite"
    cv = wa_dir / "ContactsV2.sqlite"
    if cs.exists():
        out["chatstorage"] = cs
    if cv.exists():
        out["contacts"] = cv
    return out


def locate_wa_dbs(backup: Path) -> dict[str, Path]:
    """Map wanted WhatsApp DBs to their hashed on-disk paths via Manifest.db."""
    man = sqlite3.connect(f"file:{backup / 'Manifest.db'}?mode=ro", uri=True)
    out: dict[str, Path] = {}
    for rel, tag in _WANTED.items():
        row = man.execute(
            "SELECT fileID FROM Files WHERE relativePath = ? "
            "AND domain LIKE '%WhatsApp%' LIMIT 1", (rel,)).fetchone()
        if not row:
            continue
        fid = row[0]
        path = backup / fid[:2] / fid
        if path.exists():
            out[tag] = path
    man.close()
    return out


def build_map(dbs: dict[str, Path]) -> dict[str, tuple[str, str | None, str, int]]:
    """jid_key -> (name, phone, source, priority). Best (lowest) priority kept."""
    resolved: dict[str, tuple[str, str | None, str, int]] = {}

    def put(key: str | None, name: str | None, phone: str | None,
            source: str, prio: int) -> None:
        key = _bare(key)
        name = (name or "").strip() or None
        if name:  # unpack WhatsApp's base64 LID blobs: Keep an embedded real
            is_blob, recovered = decode_lid_name(name)  # name, drop empty ones.
            if is_blob:
                name = recovered
        if not key or not name:
            return
        cur = resolved.get(key)
        if cur is None or prio < cur[3]:
            resolved[key] = (name, phone, source, prio)

    if "contacts" in dbs:
        cv = sqlite3.connect(f"file:{dbs['contacts']}?mode=ro", uri=True)
        for lid, full, given, phone, waid in cv.execute(
            "SELECT ZLID, ZFULLNAME, ZGIVENNAME, ZPHONENUMBER, ZWHATSAPPID "
            "FROM ZWAADDRESSBOOKCONTACT"
        ):
            nm = full or given
            ph = (phone or "").strip() or None
            # Address-book name is keyed under every identifier this person has,
            # so it resolves whether the message sender is a LID or a phone jid.
            put(lid, nm, ph, "addressbook", _P_ADDRESSBOOK)
            put(phone, nm, ph, "addressbook", _P_ADDRESSBOOK)
            put(waid, nm, ph, "addressbook", _P_ADDRESSBOOK)
        cv.close()

    if "chatstorage" in dbs:
        cs = sqlite3.connect(f"file:{dbs['chatstorage']}?mode=ro", uri=True)
        for jid, cn, fn in cs.execute(
            "SELECT ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME FROM ZWAGROUPMEMBER"
        ):
            put(jid, cn or fn, None, "groupmember", _P_GROUPMEMBER)
        for jid, push in cs.execute(
            "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME"
        ):
            put(jid, push, None, "pushname", _P_PUSHNAME)
        cs.close()

    return resolved


def group_member_counts(dbs: dict[str, Path]) -> dict[str, int]:
    """group_jid -> current member count, from the iOS group roster
    (ZWAGROUPMEMBER ⨝ ZWACHATSESSION), counting only ZISACTIVE members. This is
    the real group size WhatsApp shows: Unlike scope.py's distinct-*speaker*
    proxy, which over-counts (people who left, and anyone appearing under both a
    LID and a phone number). Empty when there's no ChatStorage (wa-web/VPS without
    the roster)."""
    if "chatstorage" not in dbs:
        return {}
    cs = sqlite3.connect(f"file:{dbs['chatstorage']}?mode=ro", uri=True)
    try:
        rows = cs.execute(
            "SELECT s.ZCONTACTJID, "
            "       SUM(CASE WHEN gm.ZISACTIVE = 1 THEN 1 ELSE 0 END) "
            "FROM ZWAGROUPMEMBER gm "
            "JOIN ZWACHATSESSION s ON s.Z_PK = gm.ZCHATSESSION "
            "WHERE s.ZCONTACTJID LIKE '%@g.us' "
            "GROUP BY s.ZCONTACTJID"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}  # older ChatStorage without these tables/columns
    finally:
        cs.close()
    return {jid: n for jid, n in rows if jid and n}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--backup", default=None,
                    help="iOS backup dir (default: newest under ~/Backup/iPhone)")
    ap.add_argument("--wa-dir", default=None,
                    help="dir holding ChatStorage.sqlite + ContactsV2.sqlite "
                         "(VPS mode; read directly, no iOS backup)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report resolution stats without writing")
    args = ap.parse_args()

    # VPS mode: Read the uploaded WhatsApp DBs straight from a directory.
    if args.wa_dir:
        wa_dir = Path(args.wa_dir).expanduser()
        if not wa_dir.is_dir():
            logger.warning("--wa-dir %s does not exist: Skipping contact "
                           "resolution; senders stay as raw ids", wa_dir)
            return 0
        dbs = wa_dbs_from_dir(wa_dir)
        if not dbs:
            logger.warning("--wa-dir %s has no ChatStorage.sqlite/ContactsV2.sqlite "
                           "- skipping", wa_dir)
            return 0
        logger.info("reading WhatsApp DBs from %s", wa_dir)
    else:
        backup = find_backup(args.backup)
        if backup is None:
            logger.warning("no iOS backup found (looked in %s): Skipping contact "
                           "resolution; senders stay as raw ids", args.backup or DEFAULT_BACKUP_ROOT)
            return 0
        logger.info("reading WhatsApp DBs from backup %s", backup)

        dbs = locate_wa_dbs(backup)
        if not dbs:
            logger.warning("backup has no WhatsApp ChatStorage/ContactsV2: Skipping")
            return 0

    resolved = build_map(dbs)
    logger.info("built %d name mappings (sources: %s)", len(resolved),
                ", ".join(sorted(dbs)))

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")
    with open(os.path.join(os.path.dirname(__file__), "db", "schema.sql")) as f:
        conn.executescript(f.read())

    # Coverage against the senders we actually display.
    senders = [s for (s,) in conn.execute(
        "SELECT DISTINCT sender FROM messages WHERE from_me = 0 AND sender IS NOT NULL")]
    hit = sum(1 for s in senders if not s.isdigit() or _bare(s) in resolved)
    msg_rows = conn.execute(
        "SELECT sender, COUNT(*) FROM messages WHERE from_me = 0 AND sender IS NOT NULL "
        "GROUP BY sender").fetchall()
    tot = sum(c for _, c in msg_rows)
    msg_hit = sum(c for s, c in msg_rows if not s.isdigit() or _bare(s) in resolved)
    logger.info("resolves %d/%d distinct senders (%d%%); %d/%d messages (%d%%)",
                hit, len(senders), 100 * hit // max(1, len(senders)),
                msg_hit, tot, 100 * msg_hit // max(1, tot))

    if args.dry_run:
        logger.info("dry-run: not writing")
        conn.close()
        return 0

    conn.executemany(
        "INSERT INTO contacts (jid_key, name, phone, source) VALUES (?,?,?,?) "
        "ON CONFLICT(jid_key) DO UPDATE SET "
        "name=excluded.name, phone=excluded.phone, source=excluded.source, "
        "updated_at=datetime('now')",
        [(k, v[0], v[1], v[2]) for k, v in resolved.items()])
    conn.commit()
    logger.info("wrote %d contacts -> %s", len(resolved), args.db)

    # Heal any LID-blob names left in the table from earlier runs (idempotent).
    upd, dele = sweep_lid_tokens(conn)
    if upd or dele:
        conn.commit()
        logger.info("swept LID blobs: recovered %d real names, dropped %d empties",
                    upd, dele)

    # True group sizes from the roster (the UI shows these instead of the
    # speaker proxy). Only updates groups present in the roster. Leaves the rest.
    counts = group_member_counts(dbs)
    if counts:
        conn.executemany(
            "UPDATE chats SET n_members = ? WHERE chat_id = ?",
            [(n, jid) for jid, n in counts.items()])
        conn.commit()
        logger.info("set n_members for %d groups from the roster", len(counts))

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

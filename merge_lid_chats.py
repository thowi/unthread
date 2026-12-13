#!/usr/bin/env python3
"""Reconcile duplicate @lid 1:1 chats into their phone-number (PN) chat.

Why this exists
---------------
WhatsApp addresses the same 1:1 conversation two ways: By phone number
(``<n>@s.whatsapp.net``, "PN") or by a hidden LID (``<n>@lid``), depending on
context. Before the bridge's forward-fix (``resolveChatPN``, commit baf8ce8),
live messages captured under a @lid landed on a SEPARATE chat from the
phone-backup history, so one contact split into two chats (see
docs/lid-dedup.md). The forward-fix stops NEW splits. This reconciles the ones
already captured: It re-keys the @lid chat's messages onto the PN chat and
deletes the emptied @lid chat row.

It doubles as a standing janitor: Run every analyze, it is a no-op once no @lid
chat has both a mapping and an existing PN target, and it cleans up any future
@lid chat the forward-fix missed (mapping unknown at capture time).

Mapping source
--------------
The bridge's whatsmeow session DB (``unthread-bridge-session.db``) holds the
authoritative LID<->PN map in ``whatsmeow_lid_map(lid, pn)``: Bare user-parts,
no @server suffix. For each ``<lid>@lid`` chat we look up its ``pn`` and target
``<pn>@s.whatsapp.net``.

Safety
------
- **Additive to PN, idempotent.** Messages are re-keyed (``UPDATE chat_id``),
  never lost. Only a TRUE duplicate: A lid message whose PN twin already exists
  under the exact ingest identity ``(from_me, canon(key_id))``: Is dropped,
  after backfilling its full ``stanza_id`` / ``sender_jid`` onto the surviving
  PN row (the same enrichment ingest's ON CONFLICT does). Re-runs find nothing
  to do.
- **Best-effort.** A missing/unreadable session DB (e.g. on the Mac, where the
  bridge doesn't run) skips with exit 0: Like repair_stanza_ids.py with a
  missing ChatStorage. No mapping / no PN target ⇒ that @lid chat is left as-is.
- Runs under analyze.sh, which snapshots the DB first (backup_db.sh). Use
  ``--dry-run`` to preview counts without writing.

Usage:
    uv run merge_lid_chats.py [--db PATH] [--session-db PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
from pathlib import Path

from config import DEFAULT_DB
from ingest import _KEY_CANON_LEN  # the ONE canonical dedup-key length

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("merge_lid_chats")

_LID_SUFFIX = "@lid"
_PN_SERVER = "@s.whatsapp.net"

# Prod path of the bridge's whatsmeow session DB (UNTHREAD_BRIDGE_DATA_DIR/unthread-bridge-
# session.db, see deploy/systemd/unthread-bridge.service). Overridable. On the
# Mac it won't exist, so the merge simply skips.
_DEFAULT_SESSION_DB = "/var/lib/unthread/bridge/unthread-bridge-session.db"

# Analysis / app-state tables keyed by chat_id whose @lid rows are stale once the
# chat is merged (out-of-scope @lid 1:1s have none in practice, deleted so the
# final FK delete of the chat row can't fail on a stray reference).
_CHAT_STATE_TABLES = ("wa_state_sync", "wa_send_queue")


def _bare(jid: str) -> str:
    """The user part of a JID (drop any @server / device suffix)."""
    return jid.split("@", 1)[0]


def load_lid_map(session_db: Path) -> dict[str, str]:
    """``{bare_lid: bare_pn}`` from the bridge session DB. ``{}`` if unavailable."""
    if not session_db.is_file():
        logger.warning("no bridge session DB at %s: Skipping LID merge", session_db)
        return {}
    # Read-only, but NOT immutable: The bridge writes this DB live (learns
    # mappings), so read the committed WAL state rather than assuming a static
    # file. A slightly stale map is fine: The merge only ever adds mappings.
    conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True)
    try:
        try:
            rows = conn.execute("SELECT lid, pn FROM whatsmeow_lid_map").fetchall()
        except sqlite3.OperationalError as e:
            logger.warning("whatsmeow_lid_map unreadable (%s): Skipping LID merge", e)
            return {}
    finally:
        conn.close()
    return {_bare(str(lid)): _bare(str(pn)) for lid, pn in rows if lid and pn}


def _merge_one(conn: sqlite3.Connection, lid_chat: str, target: str) -> tuple[int, int]:
    """Re-key ``lid_chat``'s messages onto ``target`` (dropping true dups), then
    delete the emptied @lid chat + its stale state. Returns (moved, dropped)."""
    moved = dropped = 0
    rows = conn.execute(
        "SELECT msg_id, from_me, key_id, stanza_id, sender_jid "
        "FROM messages WHERE chat_id = ?", (lid_chat,)).fetchall()
    for msg_id, from_me, key_id, stanza_id, sender_jid in rows:
        canon = key_id[:_KEY_CANON_LEN] if key_id else None
        twin = None
        if canon:
            # The PN twin under ingest's exact dedup identity (chat, from_me,
            # canon(key_id)). key_id lengths differ across sources (iOS truncates
            # to 17), so compare on the canonical prefix, not the raw id.
            twin = conn.execute(
                "SELECT msg_id FROM messages "
                f"WHERE chat_id = ? AND from_me = ? AND substr(key_id,1,{_KEY_CANON_LEN}) = ? "
                "LIMIT 1", (target, from_me, canon)).fetchone()
        if twin:
            # Keep the PN-side row. Backfill the full ids it may lack from the
            # live lid row (ingest does the same on a wa-web re-touch), then drop
            # the lid duplicate. reactions have no ON DELETE CASCADE → delete
            # first. media_cache / saved_messages cascade on the message delete.
            conn.execute(
                "UPDATE messages SET stanza_id = COALESCE(stanza_id, ?), "
                "sender_jid = COALESCE(sender_jid, ?) WHERE msg_id = ?",
                (stanza_id, sender_jid, twin[0]))
            # Carry the lid row's triage onto the twin before it cascades away,
            # the two rows are the same message, so dropping one must not un-hide
            # it. COALESCE: An existing mark on the twin wins.
            conn.execute(
                """INSERT INTO message_triage (msg_id, archived_at, snoozed_until)
                   SELECT ?, archived_at, snoozed_until
                   FROM message_triage WHERE msg_id = ?
                   ON CONFLICT(msg_id) DO UPDATE SET
                     archived_at = COALESCE(message_triage.archived_at,
                                            excluded.archived_at),
                     snoozed_until = COALESCE(message_triage.snoozed_until,
                                              excluded.snoozed_until)""",
                (twin[0], msg_id))
            conn.execute("DELETE FROM reactions WHERE msg_id = ?", (msg_id,))
            conn.execute("DELETE FROM messages WHERE msg_id = ?", (msg_id,))
            dropped += 1
        else:
            conn.execute(
                "UPDATE messages SET chat_id = ? WHERE msg_id = ?", (target, msg_id))
            moved += 1

    # @lid 1:1s are out-of-scope (no threads/topics) in practice. Re-point
    # defensively so the chat-row delete below can't trip a foreign key.
    conn.execute("UPDATE threads SET chat_id = ? WHERE chat_id = ?", (target, lid_chat))
    conn.execute("UPDATE topics SET chat_id = ? WHERE chat_id = ?", (target, lid_chat))
    for tbl in _CHAT_STATE_TABLES:
        conn.execute(f"DELETE FROM {tbl} WHERE chat_id = ?", (lid_chat,))
    conn.execute("DELETE FROM chats WHERE chat_id = ?", (lid_chat,))
    return moved, dropped


def merge(db_path: str, lid_map: dict[str, str], dry_run: bool = False) -> tuple[int, int, int]:
    """Merge every mappable @lid 1:1 chat into its PN chat. Returns
    (chats_merged, messages_moved, duplicates_dropped)."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        lid_chats = [r[0] for r in conn.execute(
            "SELECT chat_id FROM chats WHERE chat_id LIKE '%' || ?", (_LID_SUFFIX,))]
        chats = moved = dropped = 0
        for lid_chat in lid_chats:
            pn = lid_map.get(_bare(lid_chat))
            if not pn:
                logger.info("  %s: no PN mapping, leaving as-is", lid_chat)
                continue
            target = f"{pn}{_PN_SERVER}"
            if not conn.execute(
                    "SELECT 1 FROM chats WHERE chat_id = ?", (target,)).fetchone():
                logger.info("  %s -> %s: PN chat absent, leaving as-is", lid_chat, target)
                continue
            m, d = _merge_one(conn, lid_chat, target)
            chats += 1; moved += m; dropped += d
            logger.info("  %s -> %s: moved %d, dropped %d duplicate(s)",
                        lid_chat, target, m, d)
        if dry_run:
            conn.rollback()
            logger.info("[dry-run] rolled back: No changes written")
        else:
            conn.commit()
        return chats, moved, dropped
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--session-db", default=os.environ.get(
        "UNTHREAD_BRIDGE_SESSION_DB", _DEFAULT_SESSION_DB),
        help="bridge whatsmeow session DB holding whatsmeow_lid_map")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    lid_map = load_lid_map(Path(args.session_db).expanduser())
    if not lid_map:
        return 0  # no map available → nothing to do (best-effort, like stanza repair)
    logger.info("loaded %d LID->PN mapping(s) from %s", len(lid_map), args.session_db)
    chats, moved, dropped = merge(args.db, lid_map, dry_run=args.dry_run)
    logger.info("%s%d chat(s) merged: moved %d message(s), dropped %d duplicate(s)",
                "[dry-run] " if args.dry_run else "", chats, moved, dropped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Phase E: Put a reply in the thread of the message it answers.

`messages.reply_key_id` records which message a reply quotes. Nothing that
decides thread membership read it: thread.py cuts by calendar day,
disentangle.py splits a day by what an LLM makes of the text, and
merge_threads.py stitches days by cosine between whole-thread vectors. A reply
therefore landed wherever its whole DAY scored. Measured on the archive
(2026-08-31), **13.3% of in-scope replies sat in a different thread from their
parent**, a third of them less than an hour apart.

This moves the reply to its parent's thread. Deterministic, no API, and it acts
on the strongest evidence the corpus holds: A link the sender drew by hand.

Two bounds keep it honest:

  - **A gap cap** (``--max-gap-days``, default MERGE_WINDOW_DAYS). The longest
    parent-to-reply gap in the archive is 541 days, and following that edge would
    drag today's message into a thread from 18 months ago. 87% of the mis-placed
    replies are inside 3 days, so the cap costs little and removes the risk.
  - **Chat identity.** A thread never spans chats, so neither does a move.

Reply chains (A <- B <- C) resolve in one pass because replies are processed in
timestamp order: B has already moved to A's thread by the time C is resolved.

(Phase D in docs/threading-design.md is semantic search, which shipped first.)

Runs AFTER merge_threads.py, so it is the last step that changes membership and
the embed/summarize passes that follow see final threads. Deliberately NOT in
analyze.sh: That pass feeds disentangle.py, which re-groups a day-thread's
messages wholesale and would undo (or scramble) a cross-day move. The live sync
path runs refine_scoped.sh seconds later, so a reply still lands in its thread
within one sync.

Usage:
    uv run reply_threads.py [--db ...] [--chats CSV] [--max-gap-days N] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import sqlite3

from config import DEFAULT_DB, MERGE_WINDOW_DAYS

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("reply_threads")

# The iOS exporter truncates key_id to 17 characters (ZSTANZAID[:17]), so a
# reply captured by the bridge under its full id does not match its parent's
# stored key_id by equality. Three lookups in falling order of confidence, all
# measured on the archive: key_id resolves 11524 of 12422 reply links, stanza_id
# a further 679, and a 17-char prefix 10871. See repair_stanza_ids.py.
_KEY_PREFIX_LEN = 17


def _parent_index(rows) -> tuple[dict, dict, dict]:
    """Three maps from a message's various ids to its row, for reply lookup."""
    by_key, by_stanza, by_prefix = {}, {}, {}
    for r in rows:
        if r["key_id"]:
            by_key.setdefault(r["key_id"], r)
            by_prefix.setdefault(r["key_id"][:_KEY_PREFIX_LEN], r)
        if r["stanza_id"]:
            by_stanza.setdefault(r["stanza_id"], r)
    return by_key, by_stanza, by_prefix


def _resolve(ref: str, by_key, by_stanza, by_prefix):
    """The message `ref` points at, or None. Confidence order, see _KEY_PREFIX_LEN."""
    return (by_key.get(ref) or by_stanza.get(ref)
            or by_prefix.get(ref[:_KEY_PREFIX_LEN]))


def plan_moves(messages, max_gap_s: int) -> dict[int, int]:
    """Reply edges → {msg_id: thread_id it should move to}.

    `messages` is every threaded in-scope message, in (ts, msg_id) order, each a
    mapping with msg_id / chat_id / ts / key_id / stanza_id / reply_key_id /
    thread_id. Pure and side-effect free so the rules are testable without a DB.
    """
    by_key, by_stanza, by_prefix = _parent_index(messages)
    # Where each message currently sits, updated as moves are planned: A reply
    # chain then follows its parent in this same pass.
    thread_of = {m["msg_id"]: m["thread_id"] for m in messages}
    moves: dict[int, int] = {}
    for m in messages:
        ref = m["reply_key_id"]
        if not ref:
            continue
        parent = _resolve(ref, by_key, by_stanza, by_prefix)
        if parent is None or parent["msg_id"] == m["msg_id"]:
            continue
        if parent["chat_id"] != m["chat_id"]:
            continue
        target = thread_of.get(parent["msg_id"])
        if target is None or target == thread_of[m["msg_id"]]:
            continue
        # A reply is always later than its parent. Guard anyway: A clock skew
        # would otherwise read as a zero gap and pass the cap for free.
        gap = m["ts"] - parent["ts"]
        if gap < 0 or gap > max_gap_s:
            continue
        moves[m["msg_id"]] = target
        thread_of[m["msg_id"]] = target
    return moves


def _restate(conn, thread_ids) -> None:
    """Recompute n_msgs/start_ts/end_ts/last_active_ts from the messages a thread
    now owns. Threads left empty are swept by the caller."""
    for tid in thread_ids:
        row = conn.execute(
            "SELECT MIN(ts), MAX(ts), COUNT(*) FROM messages WHERE thread_id = ?",
            (tid,)).fetchone()
        if row and row[2]:
            conn.execute(
                "UPDATE threads SET start_ts=?, end_ts=?, last_active_ts=?, n_msgs=? "
                "WHERE thread_id=?", (int(row[0]), int(row[1]), int(row[1]), row[2], tid))


def _sweep_orphans(conn, thread_ids) -> int:
    """Drop any of `thread_ids` that no longer owns a message.

    Enrichment rows reference threads with no ON DELETE CASCADE and foreign_keys
    is ON, so children go before the parent. Mirrors thread.py's sweep.
    """
    orphans = [t for t in thread_ids if not conn.execute(
        "SELECT 1 FROM messages WHERE thread_id = ? LIMIT 1", (t,)).fetchone()]
    if orphans:
        params = [(t,) for t in orphans]
        conn.executemany("DELETE FROM thread_embeddings WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM thread_topics WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM threads WHERE thread_id = ?", params)
    return len(orphans)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None,
                    help="comma-separated chat_ids to process ONLY (scoped "
                         "live-sync mode, mirrors thread.py --chats). Omit for "
                         "all in-scope.")
    ap.add_argument("--max-gap-days", type=int, default=MERGE_WINDOW_DAYS,
                    help="ignore a reply this much later than its parent "
                         "(default %(default)s)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would move, then exit")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    chat_filter, params = "", []
    if args.chats is not None:
        chat_ids = [s.strip() for s in args.chats.split(",") if s.strip()]
        chat_filter = f"AND m.chat_id IN ({','.join('?' * len(chat_ids))})"
        params = chat_ids

    rows = conn.execute(f"""
        SELECT m.msg_id, m.chat_id, m.ts, m.key_id, m.stanza_id, m.reply_key_id,
               m.thread_id
        FROM messages m JOIN chats c ON c.chat_id = m.chat_id
        WHERE c.in_scope = 1 AND m.thread_id IS NOT NULL {chat_filter}
        ORDER BY m.ts, m.msg_id
    """, params).fetchall()

    moves = plan_moves(rows, args.max_gap_days * 86400)
    n_replies = sum(1 for r in rows if r["reply_key_id"])
    logger.info("%d threaded messages, %d with a reply edge → %d to move",
                len(rows), n_replies, len(moves))
    if args.dry_run or not moves:
        if not moves:
            logger.info("nothing to do")
        return 0

    # Threads on BOTH sides change: The source loses a message (and may empty),
    # the target gains one. Collect before the update, while the old ids are
    # still readable.
    was = {r["msg_id"]: r["thread_id"] for r in rows}
    touched = {was[mid] for mid in moves} | set(moves.values())

    conn.executemany("UPDATE messages SET thread_id = ? WHERE msg_id = ?",
                     [(t, m) for m, t in moves.items()])
    _restate(conn, touched)
    n_orphans = _sweep_orphans(conn, touched)
    conn.commit()
    conn.close()

    logger.info("moved %d replies into their parent's thread, %d threads emptied",
                len(moves), n_orphans)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

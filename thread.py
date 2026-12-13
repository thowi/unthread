#!/usr/bin/env python3
"""Phase-A threading: Split in-scope chats into day-window threads.

Deterministic, no API, fully reversible. Each in-scope chat's non-meta messages
are cut into calendar days (THREAD_TZ, at THREAD_DAY_CUT_HOUR: A quiet hour),
and **each chat-day becomes one thread**. This is a deliberately coarse baseline:
busy days that actually hold several parallel conversations stay lumped until the
Phase C LLM disentangler splits them, and continuations spanning midnight stay
split until the Phase B cross-day merge rejoins them. Coarse but never wrong, and
it heals as later phases land.

  stable_key = hash(chat_id | earliest msg_id)  → stable across re-runs and, later,
  cross-day merges (a merged thread inherits the earliest constituent's key). This
  makes re-threading idempotent and gives the deferred archive/hide feature a
  durable handle.

Meta/system messages are never threaded (thread_id stays NULL). Out-of-scope
chats get no threads at all: They remain ingested and full-text searchable only.

Scoped mode (``--chats a@..,b@..``) rethreads ONLY the named chats, leaving every
other chat's threads untouched. Because stable_key = hash(chat_id | earliest
msg_id) is per-chat, a scoped rebuild produces byte-identical threads to a full
pass for those chats, so an incremental wa-web sync can re-thread just the handful
of chats it touched instead of resetting and rebuilding all in-scope chats.

Usage:
    uv run thread.py [--db unthread.db] [--chats CHAT_ID,CHAT_ID,...]
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from config import DEFAULT_DB, THREAD_DAY_CUT_HOUR, THREAD_TZ

METHOD = "daywindow"


def chat_day(ts: int, tz: ZoneInfo, cut_hour: int) -> str:
    """The calendar day (ISO string) a UTC epoch ts belongs to, in tz, with the
    day boundary shifted to cut_hour so e.g. a 02:00 message counts as the
    previous day's conversation."""
    local = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz)
    return (local - timedelta(hours=cut_hour)).date().isoformat()


def _stable_key(chat_id: str, earliest_msg_id: int) -> str:
    return hashlib.sha256(f"{chat_id}|{earliest_msg_id}".encode()).hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None,
                    help="comma-separated chat_ids to (re)thread ONLY (scoped mode "
                         "for incremental syncs). Omit for a full pass over every "
                         "in-scope chat.")
    args = ap.parse_args()

    targets = None
    if args.chats is not None:
        targets = [c for c in (s.strip() for s in args.chats.split(",")) if c]

    tz = ZoneInfo(THREAD_TZ)
    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    if targets is not None:
        # Stage the touched chat_ids in a temp table so we can restrict by them
        # without bumping into SQLite's bound-parameter limit when a sync touched
        # many chats. Scoped runs only ever see/reset these chats.
        conn.execute("CREATE TEMP TABLE _touched(chat_id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT OR IGNORE INTO _touched(chat_id) VALUES (?)",
            [(c,) for c in targets])
        in_scope = [r[0] for r in conn.execute(
            "SELECT chat_id FROM chats WHERE in_scope = 1 "
            "AND chat_id IN (SELECT chat_id FROM _touched)")]
        # Reset assignments for ONLY the touched chats (a touched chat that just
        # left scope thereby loses its threads, untouched chats keep theirs).
        conn.execute(
            "UPDATE messages SET thread_id = NULL "
            "WHERE thread_id IS NOT NULL "
            "AND chat_id IN (SELECT chat_id FROM _touched)")
    else:
        in_scope = [r[0] for r in conn.execute(
            "SELECT chat_id FROM chats WHERE in_scope = 1")]
        # Reset assignments so a re-run (or a chat that left scope) can't leave stale
        # thread_ids behind. Threads are re-created/upserted by stable_key below.
        conn.execute("UPDATE messages SET thread_id = NULL WHERE thread_id IS NOT NULL")

    n_threads = 0
    assignments: list[tuple[int, int]] = []  # (thread_id, msg_id)

    for chat_id in in_scope:
        rows = conn.execute(
            """SELECT msg_id, ts FROM messages
               WHERE chat_id = ? AND is_meta = 0 AND ts IS NOT NULL
               ORDER BY ts, msg_id""",
            (chat_id,),
        ).fetchall()
        if not rows:
            continue

        days: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for msg_id, ts in rows:
            days[chat_day(ts, tz, THREAD_DAY_CUT_HOUR)].append((msg_id, ts))

        for _day, members in days.items():
            # members are already in (ts, msg_id) order from the query.
            msg_ids = [m for m, _ in members]
            # Some source timestamps are fractional (WhatsApp ms): Store epoch
            # seconds as ints so downstream (Pydantic int fields) stays clean.
            tss = [int(t) for _, t in members]
            earliest = members[0][0]
            key = _stable_key(chat_id, earliest)
            thread_id = conn.execute(
                """INSERT INTO threads
                     (stable_key, chat_id, start_ts, end_ts, last_active_ts,
                      n_msgs, method)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(stable_key) DO UPDATE SET
                     chat_id=excluded.chat_id, start_ts=excluded.start_ts,
                     end_ts=excluded.end_ts, last_active_ts=excluded.last_active_ts,
                     n_msgs=excluded.n_msgs, method=excluded.method
                   RETURNING thread_id""",
                (key, chat_id, min(tss), max(tss), max(tss), len(msg_ids), METHOD),
            ).fetchone()[0]
            n_threads += 1
            assignments.extend((thread_id, m) for m in msg_ids)

    conn.executemany(
        "UPDATE messages SET thread_id = ? WHERE msg_id = ?", assignments)

    # Drop any thread that no longer owns a message. This full daywindow pass
    # reassigns every in-scope message back to its day-thread, which strips the
    # messages from the prior run's refine outputs (llm_disentangle / merged
    # threads): Leaving those rows behind as permanent orphans if we don't sweep
    # them here. So the sweep must cover ALL methods, not just 'daywindow': The
    # `thread_id NOT IN (messages…)` guard already limits it to genuinely
    # message-less rows, so a merged/LLM thread that still owns messages is never
    # touched. (refine.sh runs disentangle/merge again right after, rebuilding the
    # refinements from the fresh daywindow base.) In scoped mode, restrict the
    # sweep to the touched chats so untouched chats' threads are never considered.
    #
    # foreign_keys is ON and thread_embeddings/thread_topics reference threads
    # with no ON DELETE CASCADE, so an orphan's enrichment rows (children) must go
    # BEFORE the thread row (parent), else the parent DELETE trips the FK. (The old
    # sweep only hit 'daywindow' orphans, which carry no enrichment, so it never
    # had to.) No caller input reaches orphan_where: It's fixed SQL.
    if targets is not None:
        orphan_where = (
            "chat_id IN (SELECT chat_id FROM _touched) "
            "AND thread_id NOT IN (SELECT thread_id FROM messages "
            "WHERE thread_id IS NOT NULL)")
    else:
        orphan_where = (
            "thread_id NOT IN (SELECT thread_id FROM messages "
            "WHERE thread_id IS NOT NULL)")
    orphan_ids = [r[0] for r in conn.execute(
        f"SELECT thread_id FROM threads WHERE {orphan_where}")]
    if orphan_ids:
        params = [(t,) for t in orphan_ids]
        conn.executemany("DELETE FROM thread_embeddings WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM thread_topics WHERE thread_id = ?", params)
        conn.executemany("DELETE FROM threads WHERE thread_id = ?", params)
    # Defensive: A rebuild can also reshuffle thread ids (a paid merge earlier may
    # have deleted some day-threads we now recreate under fresh ids). Sweep any
    # enrichment row still dangling past its thread: Child-table deletes are
    # always FK-safe. Keeps re-run → refine cycles consistent.
    conn.execute("DELETE FROM thread_embeddings WHERE thread_id NOT IN "
                 "(SELECT thread_id FROM threads)")
    conn.execute("DELETE FROM thread_topics WHERE thread_id NOT IN "
                 "(SELECT thread_id FROM threads)")
    conn.commit()

    n_assigned = len(assignments)
    n_chats = len(in_scope)
    avg = n_assigned / n_threads if n_threads else 0
    conn.close()
    mode = f"scoped to {len(targets)} touched chat(s)" if targets is not None else "full pass"
    print(f"thread: {n_threads} day-window threads across {n_chats} in-scope chats ({mode})")
    print(f"  {n_assigned} messages assigned (avg {avg:.1f} msgs/thread)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

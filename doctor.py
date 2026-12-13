#!/usr/bin/env python3
"""Read-only consistency check over unthread.db.

Every check here is an invariant the app's own queries are supposed to keep. They
exist because the bugs they catch are invisible from the outside: A count and a
list quietly disagreeing looks like a normal chat until you drill in, and a
misclassified message just isn't there.

Never writes. Safe to run against prod (`ut doctor`) and cheap enough to run
after every migrate.

Usage:
    uv run doctor.py [--db unthread.db] [-v]

Exit code 0 = all invariants hold, 1 = at least one violation.
"""
from __future__ import annotations

import argparse
import os
import sqlite3

import chat_stats
import server

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "unthread.db")

# Each check: (name, what a row means, SQL returning the offending rows). The SQL
# reuses server.py's own predicate helpers rather than restating them: A check
# that restated the rule would drift with it and pass while the app was broken.
_CHECKS = [
    (
        "no ghost threads",
        "thread_id, chat_id",
        # THE bug this file was written for. A thread that renders nothing is a
        # ghost: Chat cards counted it, the thread list refused to return it, so
        # the chat sat there and drilled straight back out. The listing predicate
        # stops them being *counted*. A nonzero here means they are being
        # *created*: Classification dropping real content, or the threading
        # pipeline stranding orphan rows. Threads the user has triaged are
        # excluded: Those are empty on purpose, not a pipeline fault.
        f"""
        SELECT t.thread_id, t.chat_id FROM threads t
        WHERE {server._thread_visible()} = 0
          AND NOT EXISTS (SELECT 1 FROM messages m
                          JOIN message_triage tr ON tr.msg_id = m.msg_id
                          WHERE m.thread_id = t.thread_id)
        """,
    ),
    (
        "every message is classified",
        "msg_id, chat_id, message_type",
        # A row that is neither a system event nor media nor has anything to read
        # is one classify.py failed to place: It will never render, but it still
        # gets threaded and can strand a thread with nothing in it.
        f"""
        SELECT m.msg_id, m.chat_id, m.message_type FROM messages m
        WHERE m.is_meta = 0 AND m.is_media = 0 AND {server._BODY} IS NULL
        """,
    ),
    (
        "is_visible agrees with the predicate it replaced",
        "msg_id, chat_id, is_meta, is_media",
        # messages.is_visible (db/schema.sql, VIRTUAL generated) is what every
        # listing filters on, and triage_sql.VISIBLE_MSG is now just a reference
        # to it. The DDL lives in two places: The schema and migrate.py's ALTER
        # - and a DB migrated at a different time could hold an older definition.
        # This asserts the column still means what the app believes.
        #
        # The right-hand side deliberately RESTATES the rule rather than reusing
        # a shared constant: A check written in terms of the thing it is checking
        # would pass no matter what the column contained. Only `_BODY` is shared,
        # because that half is what the column was built from. ~200ms.
        f"""
        SELECT m.msg_id, m.chat_id, m.is_meta, m.is_media FROM messages m
        WHERE (m.is_visible = 1)
           <> (m.is_meta = 0
               AND (m.is_media = 1 OR {server._BODY} IS NOT NULL))
        """,
    ),
    (
        "every visible message in a threaded chat has a thread",
        "msg_id, chat_id, ts",
        # A threaded chat's UI renders threads and nothing else, so a message in
        # no thread is counted on the chat card (chat_stats counts messages, not
        # threads) and reachable only by search. merge_threads used to create
        # these deliberately: It dissolved every post-merge thread under
        # TOPIC_MIN_MSGS back to thread_id = NULL, which stranded ~8% of the
        # corpus. It now keeps the tail and cluster_threads.py holds it out of
        # topic clustering instead, so this should stay empty. Rows here mean
        # threading ran behind ingest, not that the tail is back: thread.py
        # re-cuts every in-scope chat, and the live sync path runs it per chat.
        f"""
        SELECT m.msg_id, m.chat_id, m.ts FROM messages m
        JOIN chats c ON c.chat_id = m.chat_id
        WHERE c.in_scope = 1 AND {server._VISIBLE_MSG} AND m.thread_id IS NULL
        """,
    ),
    (
        "chat_stats equals a from-scratch recompute",
        "chat_id, n_vis, n_in, last_ts, feed_ts, open_ts, unarch_all, unarch_in",
        # chat_stats is the only derived state the chat list trusts without
        # recomputing (docs/query-performance.md). The dirty-set triggers cannot
        # miss a runtime write, but a migration that REBUILDS a table drops its
        # triggers silently, and writes after that land unobserved. A row here is
        # a chat whose badge is lying. `uv run migrate.py` rebuilds and heals it.
        chat_stats.DRIFT,
    ),
    (
        "chat_stats gives the same answers as the live predicates",
        "chat_id, archived (cached vs live), snoozed (cached vs live)",
        # One level up from the check above: Not "are the counters right" but
        # "does the chat list reach the same verdict it would have reached the
        # slow way". The right-hand side is the original correlated-subquery
        # form, still what the WhatsApp read-state write-back evaluates, so this
        # is also the check that the app and the write-back cannot drift apart
        # and start pushing the wrong read state onto the live account.
        f"""
        WITH sn AS MATERIALIZED ({chat_stats.SNOOZE_CTE})
        SELECT c.chat_id,
               {chat_stats.archived_sql()} || '/' || {server._chat_archived_sql('c')},
               {chat_stats.snoozed_sql()}  || '/' || {server._chat_snoozed_sql('c')}
        FROM chats c
        JOIN chat_stats cs ON cs.chat_id = c.chat_id
        LEFT JOIN sn ON sn.chat_id = c.chat_id
        WHERE {chat_stats.archived_sql()} <> {server._chat_archived_sql('c')}
           OR {chat_stats.snoozed_sql()}  <> {server._chat_snoozed_sql('c')}
        """,
    ),
    (
        "every message has a source",
        "msg_id, chat_id",
        # message_type is the source's enum and the two sources' enums disagree,
        # so an unlabelled row can't be reclassified later. migrate.py backfills
        # this. A NULL here means something inserted behind ingest.py's back.
        "SELECT msg_id, chat_id FROM messages WHERE source IS NULL",
    ),
    (
        "media rows carry a kind",
        "msg_id, chat_id, message_type",
        # media_kind is the only label the UI has for media we hold no bytes for.
        "SELECT msg_id, chat_id, message_type FROM messages "
        "WHERE is_media = 1 AND media_kind IS NULL",
    ),
    (
        "announce chats are never threaded",
        "chat_id, name, n_members",
        # An announce-only group is a broadcast, so scope.py holds it out of the
        # threading pipeline whatever its size. A row here means scope hasn't run
        # since the flag arrived: The chat is still being threaded, summarized and
        # embedded, which is exactly the spend the flag exists to avoid.
        "SELECT chat_id, name, n_members FROM chats "
        "WHERE COALESCE(is_announce, 0) = 1 AND in_scope = 1",
    ),
    (
        "receipts only on my own messages",
        "msg_id, chat_id, kind",
        # A receipt says "a recipient got/read this", which is only meaningful for
        # something I sent. On an incoming message it would render as me having
        # been read by the person who wrote it. api/ingest.py enforces from_me at
        # the door, so a row here means something wrote receipts behind it.
        "SELECT r.msg_id, m.chat_id, r.kind FROM message_receipts r "
        "JOIN messages m ON m.msg_id = r.msg_id WHERE m.from_me = 0",
    ),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="print the offending rows (first 10 per check)")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    failed = 0
    print(f"doctor: db={args.db}")
    for name, columns, sql in _CHECKS:
        rows = conn.execute(sql).fetchall()
        if rows:
            failed += 1
            print(f"  FAIL  {name}: {len(rows)} violation(s)")
            if args.verbose:
                print(f"        ({columns})")
                for r in rows[:10]:
                    print(f"        {r}")
        else:
            print(f"  ok    {name}")
    conn.close()
    print(f"doctor: {len(_CHECKS) - failed}/{len(_CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

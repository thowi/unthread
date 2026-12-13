#!/usr/bin/env python3
"""Per-chat change gate for the nightly refine: Skip chats nothing touched.

The nightly refine.sh --if-changed used to re-cut EVERY in-scope chat, although
on a typical night only a handful gained messages (the run-level .refine-sig
marker gates whole runs, not chats). Because every scoped step is byte-identical
to a full pass for its chats (thread.py documents this, merge never crosses
chats), skipping unchanged chats changes nothing about the result: It just
avoids rewriting thread_id on ~50k messages inside write transactions while the
live server is serving (the SQLite write-lock contention pattern).

`begin` prints the CSV of chats the run must touch and snapshots every chat's
current signature to a file. `commit` upserts that snapshot into
refine_chat_sigs after a successful run. The snapshot is taken up front so a
sync landing mid-refine is never marked processed. A chat must be touched when:

  - it is in scope and its signature (msg count + newest ingested_at) moved, or
    was never recorded.
  - It is in scope but has no threads (just entered scope).
  - It has threads but left scope (thread.py's scoped sweep clears them).

Usage:
    uv run refine_gate.py [--db ...] begin  --snapshot FILE   # prints CSV
    uv run refine_gate.py [--db ...] commit --snapshot FILE
"""
from __future__ import annotations

import argparse
import sqlite3

from config import DEFAULT_DB

_SIG_CTE = """
    SELECT chat_id, COUNT(*) || ':' || COALESCE(MAX(ingested_at), '') AS sig
    FROM messages GROUP BY chat_id
"""

_CHANGED = f"""
    WITH sig AS ({_SIG_CTE})
    SELECT c.chat_id FROM chats c
    LEFT JOIN sig s ON s.chat_id = c.chat_id
    LEFT JOIN refine_chat_sigs r ON r.chat_id = c.chat_id
    WHERE (c.in_scope = 1 AND s.chat_id IS NOT NULL
           AND (r.sig IS NULL OR r.sig <> s.sig))
       OR (c.in_scope = 1
           AND NOT EXISTS (SELECT 1 FROM threads t WHERE t.chat_id = c.chat_id))
       OR (c.in_scope = 0
           AND EXISTS (SELECT 1 FROM threads t WHERE t.chat_id = c.chat_id))
    ORDER BY c.chat_id
"""


def begin(conn: sqlite3.Connection, snapshot: str) -> str:
    changed = [r[0] for r in conn.execute(_CHANGED)]
    with open(snapshot, "w") as f:
        for chat_id, sig in conn.execute(_SIG_CTE):
            f.write(f"{chat_id}\t{sig}\n")
    return ",".join(changed)


def commit(conn: sqlite3.Connection, snapshot: str) -> int:
    with open(snapshot) as f:
        rows = [line.rstrip("\n").split("\t", 1) for line in f if "\t" in line]
    conn.executemany(
        "INSERT INTO refine_chat_sigs (chat_id, sig) VALUES (?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET sig = excluded.sig", rows)
    conn.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("verb", choices=["begin", "commit"])
    ap.add_argument("--snapshot", required=True,
                    help="TSV file the begin snapshot is written to / read from")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    # Mirrors db/schema.sql. Defensive: refine.sh runs no migrate, and a missing
    # table here would abort the whole nightly refine under set -e.
    conn.execute("CREATE TABLE IF NOT EXISTS refine_chat_sigs "
                 "(chat_id TEXT PRIMARY KEY, sig TEXT NOT NULL)")
    if args.verb == "begin":
        print(begin(conn, args.snapshot))
    else:
        commit(conn, args.snapshot)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

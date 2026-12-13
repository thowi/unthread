#!/usr/bin/env python3
"""The server sees what another process commits, without a restart.

The maint pipeline (analyze, refine, interests) writes from its own process.
Until 2026-12 deploy/maint.sh restarted the backend after every run, because on
2026-07-28 the server kept serving pre-run numbers (see the lifespan comment in
server.py). These tests are the proof that no restart is needed: Every pooled
reader and the write connection see a commit from a SEPARATE process, and the
watcher tells open tabs about it.

Verified to fail when a read on either kind of connection leaks its cursor.

    uv run --with pytest pytest test_external_commit_fresh.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import unittest
import uuid
from unittest import mock

from fastapi.testclient import TestClient

import server

# The pool hands connections out in turn, so this reaches each one twice.
_READS = 2 * server.READER_POOL_SIZE


def _db() -> str:
    return os.environ["UNTHREAD_DB"]


def commit_in_subprocess(sql: str) -> None:
    """Commit `sql` from another process, as the pipeline does."""
    subprocess.run(
        [sys.executable, "-c",
         "import sqlite3, sys\n"
         "c = sqlite3.connect(sys.argv[1], timeout=5)\n"
         "c.execute(sys.argv[2]); c.commit(); c.close()",
         _db(), sql],
        check=True)


def add_chat() -> None:
    commit_in_subprocess(
        f"INSERT INTO chats (chat_id, name) VALUES ('{uuid.uuid4()}@g.us', 'x')")


def count(sql: str) -> int:
    conn = sqlite3.connect(_db())
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


class ExternalCommitTest(unittest.TestCase):
    def setUp(self):
        # Rows to step through: A query with one row or none finishes at once.
        for _ in range(2):
            add_chat()
        # The tests poll by hand. The lifespan's watcher must not poll too.
        self.enterContext(
            mock.patch.object(server, "_EXTERNAL_COMMIT_POLL_S", 3600))
        # TestClient runs the lifespan, which opens the real pool.
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def chats_served(self) -> set[int]:
        return {self.client.get("/api/stats").json()["chats"]
                for _ in range(_READS)}

    def test_every_reader_sees_an_external_commit(self):
        self.chats_served()
        add_chat()
        self.assertEqual(self.chats_served(),
                         {count("SELECT COUNT(*) FROM chats")})

    def test_write_connection_sees_an_external_commit(self):
        """_settle_chat_stats checks for dirty chats, then writes, on
        app.state.db. A pinned connection reads no dirty row (or fails its
        write), and swallows both, so the dirty row stays behind."""
        self.client.get("/api/counts")
        commit_in_subprocess(
            "INSERT INTO chat_stats_dirty (chat_id) VALUES ('ext@g.us')")
        self.assertEqual(self.client.get("/api/counts").status_code, 200)
        self.assertEqual(count("SELECT COUNT(*) FROM chat_stats_dirty"), 0)

    def test_external_commits_publish_one_event_at_their_end(self):
        app = server.app
        q = app.state.events.subscribe()
        self.addCleanup(app.state.events.unsubscribe, q)

        def poll(last: int, moved: bool) -> tuple[int, bool]:
            return self.client.portal.call(
                server._check_external_commits, app, last, moved)

        last = self.client.portal.call(server._data_version, app.state.db)
        add_chat()
        last, moved = poll(last, False)
        add_chat()
        last, moved = poll(last, moved)
        self.assertTrue(q.empty(), "still committing, so no event yet")
        last, moved = poll(last, moved)
        self.assertEqual(q.get_nowait(), {"type": "external"})
        poll(last, moved)
        self.assertTrue(q.empty(), "no commit since, so no second event")


class StaleReaderTest(unittest.TestCase):
    def test_a_leaked_cursor_shows_as_stale(self):
        """The detector the watcher logs from. A cursor stepped once and kept
        pins its connection: commit() and rollback() do not release it."""
        for _ in range(2):
            add_chat()

        async def go() -> int:
            pool = server.ReaderPool(2)
            await pool.open()
            try:
                await pool.stale_idle()
                async with pool.borrow() as db:
                    cur = await db.execute("SELECT chat_id FROM chats")
                    await cur.fetchone()
                add_chat()
                try:
                    return await pool.stale_idle()
                finally:
                    await cur.close()
            finally:
                await pool.close()
        self.assertEqual(asyncio.run(go()), 1)


if __name__ == "__main__":
    unittest.main()

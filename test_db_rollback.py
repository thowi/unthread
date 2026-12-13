#!/usr/bin/env python3
"""Regression test for server.py's rollback_on_error middleware.

The whole app shares ONE aiosqlite connection. Python's sqlite3 opens an implicit
transaction on the first write and holds it until commit, so a handler that
raises between its write and its commit leaves that transaction OPEN on the
connection every other request uses. On 2026-07-31 that took prod down: The
leftover transaction blocked the out-of-process pipeline, and once it had also
read, it pinned a WAL snapshot: After which every write returned SQLITE_BUSY
*immediately* (a snapshot conflict does not invoke the busy handler, so
busy_timeout cannot rescue it) and each retry left the transaction open again.

The assertion is behavioural, not structural: After a request dies mid-write,
a SEPARATE connection must still be able to commit. That is the first domino of
the outage, and it fails without the middleware.

    uv run pytest test_db_rollback.py
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

# Point the app at a throwaway DB BEFORE importing it: Config reads UNTHREAD_DB
# at import time, and server.py derives DB_PATH from it. Under pytest conftest.py
# has already done this (and had to: By the time THIS module is imported, an
# earlier test module may already have imported server and fixed the path). This
# is the fallback for a direct `python -m unittest test_db_rollback` run.
# The same fallback for conftest's opt-out of the auth wall.
os.environ.setdefault("UNTHREAD_REQUIRE_AUTH", "0")
if "UNTHREAD_DB" not in os.environ:
    _TMP = tempfile.mkdtemp(prefix="unthread-test-")
    os.environ["UNTHREAD_DB"] = os.path.join(_TMP, "test.db")
    _c = sqlite3.connect(os.environ["UNTHREAD_DB"])
    with open(SCHEMA) as _f:
        _c.executescript(_f.read())
    _c.close()

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402


# Stands in for a handler that writes, reads, then blows up before committing,
# the shape of ingest_wa_web_reactions, which is where prod actually broke. Added
# to the app HERE rather than in server.py so no test-only route ships to prod.
@server.app.post("/api/_test/die-mid-write")
async def _die_mid_write() -> dict:
    db = server.app.state.db
    await db.execute(
        "INSERT INTO chats (chat_id, name) VALUES ('test@g.us', 'x')")
    async with db.execute("SELECT COUNT(*) FROM chats"):
        pass
    raise RuntimeError("handler blew up before commit")


# server.py ends with a catch-all SPA route, which matches any path and would
# answer this one with 405. Move the route just registered to the front so it
# wins.
server.app.router.routes.insert(0, server.app.router.routes.pop())


def other_connection_can_commit() -> bool:
    """Can a SEPARATE connection (the pipeline) still write? Short timeout so a
    leftover transaction fails fast instead of stalling the suite."""
    conn = sqlite3.connect(os.environ["UNTHREAD_DB"], timeout=2)
    try:
        conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'pipeline')",
                     (f"pipe-{id(conn)}@g.us",))
        conn.commit()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


class TestRollbackOnError(unittest.TestCase):
    def setUp(self):
        # TestClient runs the lifespan, which opens the shared connection.
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_baseline_other_connection_can_write(self):
        self.assertTrue(other_connection_can_commit(),
                        "a second connection should be able to write to a healthy DB")

    def test_failed_request_does_not_hold_the_transaction(self):
        resp = self.client.post("/api/_test/die-mid-write")
        self.assertEqual(resp.status_code, 500)
        self.assertTrue(
            other_connection_can_commit(),
            "the failed request left its transaction open: The pipeline is "
            "locked out (server.py rollback_on_error middleware)")

    def test_app_still_serves_after_a_failed_request(self):
        self.client.post("/api/_test/die-mid-write")
        self.assertEqual(self.client.get("/api/stats").status_code, 200)

    def test_the_aborted_write_is_not_persisted(self):
        self.client.post("/api/_test/die-mid-write")
        conn = sqlite3.connect(os.environ["UNTHREAD_DB"], timeout=2)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM chats WHERE chat_id = 'test@g.us'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 0, "a rolled-back handler must leave no row behind")


if __name__ == "__main__":
    unittest.main()

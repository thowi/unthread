#!/usr/bin/env python3
"""Two overlapping writes must not share a transaction.

Every write goes through app.state.db, and Python's sqlite3 holds a write's
implicit transaction open from its first statement to its commit. An archive
awaits four statements before that commit, so a second archive in that window
ran its statements INSIDE the first one's transaction: Its commit published the
first archive's marks before that archive had refreshed chat_stats, and a
failure in either rolled back both. db_write.write_tx now serializes them.

Sibling of test_settle_straddle.py (the chat-list settle in the same window) and
test_chat_list_race.py (the read side).

    uv run --with pytest pytest test_write_lock.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest import mock

from httpx import ASGITransport, AsyncClient

import chat_stats
import db_write
import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHATS = {"lock-a@s.whatsapp.net": -9201, "lock-b@s.whatsapp.net": -9202}
A, B = CHATS


def _wipe(conn: sqlite3.Connection) -> None:
    for chat, msg_id in CHATS.items():
        conn.execute("DELETE FROM message_triage WHERE msg_id = ?", (msg_id,))
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (chat,))


def _archived_on_disk() -> set[str]:
    """The chats whose archive mark is COMMITTED: Read on a separate connection,
    which cannot see the shared connection's open transaction."""
    conn = sqlite3.connect(DB)
    try:
        return {chat for chat, msg_id in CHATS.items() if conn.execute(
            "SELECT archived_at FROM message_triage WHERE msg_id = ?",
            (msg_id,)).fetchone() not in (None, (None,))}
    finally:
        conn.close()


class WriteLockTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        _wipe(conn)
        for chat, msg_id in CHATS.items():
            conn.execute("INSERT INTO chats (chat_id, name, in_scope) "
                         "VALUES (?, 'Lock', 0)", (chat,))
            # Incoming and visible, so it holds the chat open until archived.
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                "text, is_meta, source) VALUES (?, ?, ?, 0, 1000, 'hi', 0, 'ios')",
                (msg_id, chat, f"kl{msg_id}"))
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = sqlite3.connect(DB)
        _wipe(conn)
        conn.commit()
        conn.close()

    def test_a_second_archive_does_not_commit_the_first_early(self):
        while_a_held = asyncio.run(self._overlap(fail_b=False))
        self.assertEqual(set(), while_a_held)
        self.assertEqual(set(CHATS), _archived_on_disk())
        conn = sqlite3.connect(DB)
        drift = conn.execute(chat_stats.DRIFT).fetchall()
        conn.close()
        self.assertEqual([], drift)

    def test_a_failing_write_does_not_roll_back_the_first(self):
        asyncio.run(self._overlap(fail_b=True))
        self.assertEqual({A}, _archived_on_disk())

    async def _overlap(self, fail_b: bool) -> set[str]:
        """Hold archive A between its marks and its commit, run archive B, then
        let A finish. Returns what was committed while A was still held."""
        async with server.app.router.lifespan_context(server.app):
            async with AsyncClient(
                    transport=ASGITransport(app=server.app,
                                            raise_app_exceptions=False),
                    base_url="http://t") as c:
                gate, entered = asyncio.Event(), asyncio.Event()
                refresh = server._refresh_chat_stats
                calls = 0

                async def gated():
                    nonlocal calls
                    calls += 1
                    if calls == 1:      # archive A, marks written, uncommitted
                        entered.set()
                        await gate.wait()
                    elif fail_b:
                        raise RuntimeError("archive B died before its commit")
                    await refresh()
                server._refresh_chat_stats = gated
                try:
                    first = asyncio.create_task(c.post(f"/api/chats/{A}/archive"))
                    await entered.wait()
                    second = asyncio.create_task(c.post(f"/api/chats/{B}/archive"))
                    # Room for B to run as far as it can. Unserialized, it reaches
                    # its commit (or its rollback) well inside this.
                    await asyncio.sleep(0.2)
                    while_a_held = _archived_on_disk()
                    gate.set()
                    self.assertEqual(200, (await first).status_code)
                    self.assertEqual(500 if fail_b else 200,
                                     (await second).status_code)
                finally:
                    server._refresh_chat_stats = refresh
        return while_a_held


class SlowWriteLogTest(unittest.TestCase):
    def test_a_slow_write_is_journaled_with_its_lock_wait(self):
        class _Db:
            async def commit(self): pass
            async def rollback(self): pass

        async def run():
            state = SimpleNamespace(db=_Db(), write_lock=asyncio.Lock())
            async with db_write.write_tx(state):
                pass

        with mock.patch.object(db_write, "_SLOW_WRITE_S", 0.0), \
                self.assertLogs("db_write", "WARNING") as logs:
            asyncio.run(run())
        self.assertRegex(logs.output[0], r"slow write: \d+\.\ds waiting for the "
                                         r"write lock, \d+\.\ds holding it")


if __name__ == "__main__":
    unittest.main()

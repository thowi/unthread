#!/usr/bin/env python3
"""A chat-list settle must not run into, or undo, a triage write in flight.

Every write shares app.state.db, and Python's sqlite3 holds a write's implicit
transaction open until its commit. _archive_msgs awaits four statements before
that commit, so a /api/chats fired in the same moment (the next chat opening
after `e`) ran _settle_chat_stats INSIDE the archive's transaction: Its BEGIN
IMMEDIATE raised "cannot start a transaction within a transaction", and its
rollback then discarded the archive's marks. The archive still answered 200
(2026-10-16, against fixture.db).

Sibling of test_chat_list_race.py: Same shared connection, the transaction
instead of the read.

    uv run --with pytest pytest test_settle_straddle.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import unittest

from httpx import ASGITransport, AsyncClient

import chat_stats
import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHATS = {"straddle-a@s.whatsapp.net": -9101, "straddle-b@s.whatsapp.net": -9102}


def _wipe(conn: sqlite3.Connection) -> None:
    for chat, msg_id in CHATS.items():
        conn.execute("DELETE FROM message_triage WHERE msg_id = ?", (msg_id,))
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (chat,))


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class SettleStraddleTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        _wipe(conn)
        for chat, msg_id in CHATS.items():
            conn.execute("INSERT INTO chats (chat_id, name, in_scope) "
                         "VALUES (?, 'Straddle', 0)", (chat,))
            # Incoming and visible, so it holds the chat open until archived.
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                "text, is_meta, source) VALUES (?, ?, ?, 0, 1000, 'hi', 0, 'ios')",
                (msg_id, chat, f"ks{msg_id}"))
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = sqlite3.connect(DB)
        _wipe(conn)
        conn.commit()
        conn.close()

    def test_a_settle_inside_two_archives_loses_neither(self):
        logs = _Records()
        server.logger.addHandler(logs)
        try:
            asyncio.run(self._overlap())
        finally:
            server.logger.removeHandler(logs)

        conn = sqlite3.connect(DB)
        archived = {chat for chat, msg_id in CHATS.items() if conn.execute(
            "SELECT archived_at FROM message_triage WHERE msg_id = ?",
            (msg_id,)).fetchone() not in (None, (None,))}
        drift = conn.execute(chat_stats.DRIFT).fetchall()
        conn.close()
        self.assertEqual(set(CHATS), archived)
        self.assertEqual([], drift)
        self.assertFalse([m for m in logs.messages if "chat_stats" in m], logs.messages)

    async def _overlap(self) -> None:
        """Hold archive A open between its marks and its commit, settle the chat
        list in that window, archive B, then let A finish."""
        a, b = CHATS
        async with server.app.router.lifespan_context(server.app):
            async with AsyncClient(
                    transport=ASGITransport(app=server.app),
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
                    await refresh()
                server._refresh_chat_stats = gated
                try:
                    first = asyncio.create_task(c.post(f"/api/chats/{a}/archive"))
                    await entered.wait()
                    self.assertEqual(200, (await c.get("/api/chats")).status_code)
                    # B waits on A's write lock (test_write_lock.py), so it can
                    # only finish once A is released.
                    second = asyncio.create_task(
                        c.post(f"/api/chats/{b}/archive"))
                    gate.set()
                    self.assertEqual(200, (await first).status_code)
                    self.assertEqual(200, (await second).status_code)
                finally:
                    server._refresh_chat_stats = refresh


if __name__ == "__main__":
    unittest.main()

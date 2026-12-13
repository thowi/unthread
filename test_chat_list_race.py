#!/usr/bin/env python3
"""A chat archived DURING a chat-list request must not be reported as open.

Requests interleave at every `await`. `/api/chats` settles chat_stats and then
runs its query as two of those awaits: An archive that commits in between is
answered with a cache that predates it: A POST-archive response saying the chat
is still open. Nothing on the client can defend against that (the response is
newer than the mutation, so React Query rightly trusts it) and staleTime keeps it
for a minute, which is how an archived chat came back and stayed back until a
hard reload (2026-08-07).

Since the reader pool, this pins a second thing: the archive commits on
app.state.db and this response reads from a POOLED connection, so passing also
says a pooled reader sees a write committed mid-request. That is WAL doing its
job (each `async with db.execute` is its own read transaction, so the next one
starts after the commit), and it is the assumption every converted read endpoint
rests on.

Sibling of test_chat_stats.test_a_write_between_recompute_and_clear_keeps_its_flag
- same straddle, the read side instead of the write side.

    uv run --with pytest pytest test_chat_list_race.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest

from httpx import ASGITransport, AsyncClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "race@s.whatsapp.net"


def seed():
    conn = sqlite3.connect(DB)
    conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
    conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
    conn.execute(
        "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Race', 0)", (CHAT,))
    # Incoming and visible, so it holds the chat open until archived.
    conn.execute(
        "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, text, "
        "is_meta, source) VALUES (-9001, ?, 'kr1', 0, 1000, 'hello', 0, 'ios')",
        (CHAT,))
    conn.commit()
    conn.close()


class ChatListRaceTest(unittest.TestCase):
    def setUp(self):
        seed()

    def tearDown(self):
        conn = sqlite3.connect(DB)
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.commit()
        conn.close()

    def test_a_chat_archived_mid_request_is_not_reported_open(self):
        self.assertEqual(asyncio.run(self._straddle()), (True, 0))

    async def _straddle(self) -> tuple[bool, int]:
        """Archive the chat while a /api/chats request sits between its dirty
        check and its query, and report what that response says about it."""
        async with server.app.router.lifespan_context(server.app):
            async with AsyncClient(
                    transport=ASGITransport(app=server.app),
                    base_url="http://t") as c:
                gate, entered = asyncio.Event(), asyncio.Event()
                settle = server._settle_chat_stats

                async def gated():
                    await settle()      # the dirty check, BEFORE the archive
                    entered.set()
                    await gate.wait()   # ... and the query AFTER it
                server._settle_chat_stats = gated
                try:
                    page = asyncio.create_task(c.get("/api/chats"))
                    await entered.wait()
                    r = await c.post(f"/api/chats/{CHAT}/archive")
                    self.assertEqual(r.status_code, 200)
                    gate.set()
                    row = self._row((await page).json())
                finally:
                    server._settle_chat_stats = settle
                return bool(row["archived"]), row["n_open"]

    def _row(self, page: dict) -> dict:
        return next(c for c in page["chats"] if c["chat_id"] == CHAT)


if __name__ == "__main__":
    unittest.main()

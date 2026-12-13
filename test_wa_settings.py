#!/usr/bin/env python3
"""WhatsApp's own mute and pin land on the chat (api/ingest._apply_wa_settings).

The value is easy to mishandle in two ways, so both are pinned here: 0 is a real
value that must OVERWRITE (it is what an unmute looks like, and treating it as
"nothing to say" would leave a chat muted forever), and -1 means muted forever
rather than a timestamp in 1969.

    uv run --with pytest pytest test_wa_settings.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest

import aiosqlite

from api.ingest import _apply_wa_settings

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "muted@g.us"
UNKNOWN = "never-seen@g.us"


def _apply(settings: dict) -> int:
    """Run the projection on a fresh connection (asyncio.run = new event loop)."""
    async def go():
        db = await aiosqlite.connect(DB)
        try:
            return await _apply_wa_settings(db, settings)
        finally:
            await db.close()
    return asyncio.run(go())


class WaSettingsTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        self.conn.execute("DELETE FROM chats")
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, chat_type) VALUES (?, 'Muted', 'group')",
            (CHAT,))
        self.conn.commit()

    def _muted(self, chat_id: str = CHAT):
        row = self.conn.execute(
            "SELECT wa_muted_until FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row[0] if row else None

    def _pinned(self):
        return self.conn.execute(
            "SELECT wa_pinned FROM chats WHERE chat_id = ?", (CHAT,)).fetchone()[0]

    def test_muted_forever(self):
        self.assertEqual(_apply({CHAT: {"muted_until": -1}}), 1)
        self.assertEqual(self._muted(), -1)

    def test_timed_mute_keeps_its_second(self):
        _apply({CHAT: {"muted_until": 1788000000}})
        self.assertEqual(self._muted(), 1788000000)

    def test_zero_clears_a_mute(self):
        _apply({CHAT: {"muted_until": -1}})
        _apply({CHAT: {"muted_until": 0}})
        self.assertEqual(self._muted(), 0)

    def test_an_unknown_chat_is_skipped_not_invented(self):
        # Same rule as the group projection: No row, no insert. An empty chat in
        # the list is worse than a missing mute. The count reports what landed,
        # so an offer we drop on the floor counts 0.
        self.assertEqual(_apply({UNKNOWN: {"muted_until": -1}}), 0)
        self.assertIsNone(self._muted(UNKNOWN))

    def test_pin_lands_and_unpin_clears_it(self):
        _apply({CHAT: {"pinned": True}})
        self.assertEqual(self._pinned(), 1)
        _apply({CHAT: {"pinned": False}})
        self.assertEqual(self._pinned(), 0)

    def test_mute_and_pin_leave_each_other_alone(self):
        # A live event carries one setting. The other must survive it.
        _apply({CHAT: {"pinned": True}})
        _apply({CHAT: {"muted_until": -1}})
        self.assertEqual((self._muted(), self._pinned()), (-1, 1))
        _apply({CHAT: {"pinned": False}})
        self.assertEqual(self._muted(), -1)

    def test_junk_is_ignored(self):
        _apply({CHAT: {"muted_until": -1}})
        for junk in ({CHAT: {"muted_until": "forever"}}, {CHAT: {}}, {CHAT: None},
                     {CHAT: {"muted_until": True}}, "not a dict", None):
            _apply(junk)
            self.assertEqual(self._muted(), -1, junk)


if __name__ == "__main__":
    unittest.main()

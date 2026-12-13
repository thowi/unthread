#!/usr/bin/env python3
"""Group metadata from the bridge lands on the chat (api/ingest._apply_wa_groups).

The rule under test is an ordering one. The projection only UPDATEs chat rows
that already exist, and a group's FIRST message is what creates its row, so a
group made after the bridge last connected had its name applied to nothing, and
the app showed the raw JID until the next reconnect re-sent the snapshot. The
endpoint now applies the snapshot again after ingesting messages, and also the
stored copy of one that came in an EARLIER payload: Being added to a group sends
its name minutes before the first message (feedback #20). These tests pin the
behaviour that ordering relies on.

    uv run --with pytest pytest test_wa_groups.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest

import aiosqlite

from api.ingest import _apply_wa_groups, _stored_groups

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

NEW = "120363000000000056@g.us"       # created after the bridge connected
KNOWN = "known@g.us"


def _apply(groups: dict):
    """Run the projection on a fresh connection (asyncio.run = new event loop)."""
    async def go():
        db = await aiosqlite.connect(DB)
        try:
            return await _apply_wa_groups(db, groups)
        finally:
            await db.close()
    return asyncio.run(go())


def _stored(chat_ids: list[str]) -> dict:
    async def go():
        db = await aiosqlite.connect(DB)
        try:
            return await _stored_groups(db, chat_ids)
        finally:
            await db.close()
    return asyncio.run(go())


class WaGroupsTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        self.conn.execute("DELETE FROM chats")
        self.conn.execute("DELETE FROM wa_groups")
        self.conn.commit()

    def _chat(self, chat_id: str):
        return self.conn.execute(
            "SELECT name, is_announce, n_members FROM chats WHERE chat_id = ?",
            (chat_id,)).fetchone()

    def _add_chat(self, chat_id: str, name=None):
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, chat_type) VALUES (?, ?, 'group')",
            (chat_id, name))
        self.conn.commit()

    def test_name_lands_on_an_existing_chat(self):
        self._add_chat(NEW)
        n, changed = _apply({NEW: {"name": "Sailing", "announce": False,
                                   "member_count": 4}})
        self.assertEqual(n, 1)
        self.assertFalse(changed)
        self.assertEqual(self._chat(NEW), ("Sailing", 0, 4))

    def test_a_chat_that_does_not_exist_yet_gets_nothing(self):
        """Why the endpoint applies the snapshot a second time, after the messages."""
        _apply({NEW: {"name": "Sailing", "announce": False, "member_count": 4}})
        self.assertIsNone(self._chat(NEW))

    def test_re_applying_after_the_row_appears_names_it(self):
        """The first-message-creates-the-row case, in order."""
        groups = {NEW: {"name": "Sailing", "announce": False, "member_count": 4}}
        _apply(groups)                 # too early: No row
        self._add_chat(NEW)            # the pipeline ingests the first message
        _apply(groups)                 # the endpoint's second pass
        self.assertEqual(self._chat(NEW)[0], "Sailing")

    def test_a_name_from_an_earlier_payload_lands_on_the_new_chat(self):
        """Added to a group: Its name now, its first message minutes later."""
        _apply({NEW: {"name": "Sailing", "announce": False, "member_count": 4}})
        self._add_chat(NEW)            # a later payload's first message
        _apply(_stored([NEW]))
        self.assertEqual(self._chat(NEW), ("Sailing", 0, 4))

    def test_a_named_chat_takes_nothing_from_the_stored_copy(self):
        _apply({KNOWN: {"name": "Old", "announce": False}})
        self._add_chat(KNOWN, "Book club")
        self.assertEqual(_stored([KNOWN]), {})

    def test_an_empty_name_never_clobbers_a_known_one(self):
        self._add_chat(KNOWN, "Book club")
        _apply({KNOWN: {"name": "", "announce": False, "member_count": 9}})
        self.assertEqual(self._chat(KNOWN), ("Book club", 0, 9))

    def test_an_announce_flip_is_reported(self):
        """The caller re-derives scope only when this says the flag really moved."""
        self._add_chat(KNOWN, "Notices")
        _, changed = _apply({KNOWN: {"name": "Notices", "announce": True}})
        self.assertTrue(changed)
        self.assertEqual(self._chat(KNOWN)[1], 1)
        _, changed = _apply({KNOWN: {"name": "Notices", "announce": True}})
        self.assertFalse(changed)


if __name__ == "__main__":
    unittest.main()

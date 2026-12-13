#!/usr/bin/env python3
"""`has_open` on GET /api/chats/{id}/messages (server.py `_scope_state`).

The one answer the client cannot work out for itself. A message carries
`archived`, the archive mark alone, so a snoozed message arrives open-looking.
And a chat with nothing open is served WHOLE (there is no divider to draw), so
the feed is at its fullest exactly when it is finished. Standing in such a chat
after clearing its last thread used to leave you reading everything you had
just cleared, while the chat had already left the list. These pin the flag that
tells the conversation to leave.

    uv run --with pytest pytest test_chat_has_open.py
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "hasopen@g.us"
SELF = "self@g.us"                    # nobody else ever speaks here


class HasOpenTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        self.conn = conn
        for t in ("message_triage", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.executemany(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, ?, 0)",
            [(CHAT, "Has open"), (SELF, "Notes to self")])
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
            "content_hash) VALUES (?, ?, ?, ?, ?, 0, ?)",
            [(i, CHAT, 0, 1000 + i, f"msg {i}", f"h{i}") for i in (1, 2, 3)]
            + [(i, SELF, 1, 1000 + i, f"note {i}", f"h{i}") for i in (4, 5)])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def mark(self, col, value, *msg_ids):
        self.conn.executemany(
            f"INSERT INTO message_triage (msg_id, {col}) VALUES (?, ?)",
            [(i, value) for i in msg_ids])
        self.conn.commit()

    def feed(self, chat=CHAT, **params):
        r = self.client.get(f"/api/chats/{chat}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        return r.json()


class TestHasOpen(HasOpenTest):
    def test_untouched_chat_is_open(self):
        self.assertTrue(self.feed()["has_open"])

    def test_archiving_everything_closes_it(self):
        self.mark("archived_at", 2000, 1, 2, 3)
        self.assertFalse(self.feed()["has_open"])

    def test_one_unmarked_message_keeps_it_open(self):
        self.mark("archived_at", 2000, 1, 2)
        self.assertTrue(self.feed()["has_open"])

    def test_snoozing_everything_closes_it(self):
        self.mark("snoozed_until", int(time.time()) + 3600, 1, 2, 3)
        self.assertFalse(self.feed()["has_open"])

    def test_a_lapsed_snooze_leaves_it_open(self):
        self.mark("snoozed_until", int(time.time()) - 3600, 1, 2, 3)
        self.assertTrue(self.feed()["has_open"])

    def test_snoozed_messages_still_look_open_one_by_one(self):
        """Why the client is told: `archived` is the archive mark alone, so a
        snoozed chat's messages all say False while the chat is shut."""
        self.mark("snoozed_until", int(time.time()) + 3600, 1, 2, 3)
        page = self.feed()
        self.assertFalse(page["has_open"])
        self.assertEqual([m["archived"] for m in page["messages"]],
                         [False, False, False])

    def test_a_closed_chat_is_served_whole(self):
        """The other half of it: Nothing is being hidden, so the feed is full."""
        self.mark("archived_at", 2000, 1, 2, 3)
        page = self.feed()
        self.assertFalse(page["has_open"])
        self.assertEqual(len(page["messages"]), 3)
        self.assertIsNone(page["archived_cutoff_ts"])

    def test_my_own_messages_are_the_activity_when_i_am_alone(self):
        """A notes-to-self chat is open on my own messages, which anywhere else
        do not count (triage_sql: They can't resurface what I archived)."""
        self.assertTrue(self.feed(SELF)["has_open"])
        self.mark("archived_at", 2000, 4, 5)
        self.assertFalse(self.feed(SELF)["has_open"])

    def test_my_own_messages_alone_do_not_reopen_a_shared_chat(self):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
            "content_hash) VALUES (9, ?, 1, 2000, 'my reply', 0, 'h9')", (CHAT,))
        self.conn.commit()
        self.mark("archived_at", 2000, 1, 2, 3)
        self.assertFalse(self.feed()["has_open"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Editing one of my own messages (server.py `enqueue_send`, kind="edit").

An edit is the one outbound action with no degraded form. A reply whose target
has no recovered wire id still goes out as a quoted plain message. An edit that
can't be addressed, or that WhatsApp would refuse, must not be queued at all,
the bridge would send something the recipients silently drop, and the app would
show the new text over a message that never changed.

    uv run --with pytest pytest test_send_edit.py
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "edit@g.us"
MINE = 1          # my own text message, sent a minute ago
THEIRS = 2        # someone else's
OLD = 3           # mine, but past WhatsApp's window
NO_STANZA = 4     # mine and recent, but never had its wire id recovered
MEDIA = 5         # mine and recent, but a photo


class EditTest(unittest.TestCase):
    def setUp(self):
        now = int(time.time())
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("wa_send_queue", "messages", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'Edit')", (CHAT,))
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, "
            "ts, text, is_media, is_meta, content_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            [
                (MINE, CHAT, "3EB0MINE", None, 1, now - 60, "helo", 0, "h1"),
                (THEIRS, CHAT, "3EB0THEIRS", "Alice", 0, now - 60, "hi", 0, "h2"),
                (OLD, CHAT, "3EB0OLD", None, 1, now - 3600, "ancient", 0, "h3"),
                (NO_STANZA, CHAT, None, None, 1, now - 60, "unaddressable", 0, "h4"),
                (MEDIA, CHAT, "3EB0MEDIA", None, 1, now - 60, None, 1, "h5"),
            ])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def edit(self, target: int, text: str = "hello", action_id: str = "a1"):
        return self.client.post(
            f"/api/chats/{CHAT}/send",
            json={"action_id": action_id, "kind": "edit", "text": text,
                  "target_msg_id": target})

    def queued(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        return conn.execute(
            "SELECT kind, body, target_stanza_id FROM wa_send_queue").fetchall()

    def test_my_own_recent_message_is_editable(self):
        r = self.edit(MINE)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kind"], "edit")
        self.assertEqual(self.queued(), [("edit", "hello", "3EB0MINE")])

    def test_not_someone_elses(self):
        self.assertEqual(self.edit(THEIRS).status_code, 409)
        self.assertEqual(self.queued(), [])

    def test_not_past_the_window(self):
        r = self.edit(OLD)
        self.assertEqual(r.status_code, 409)
        self.assertIn("15 minutes", r.json()["detail"])
        self.assertEqual(self.queued(), [])

    def test_not_without_a_wire_id(self):
        # A reply degrades to a quoted plain send here. An edit cannot: There is
        # no other message it could mean.
        self.assertEqual(self.edit(NO_STANZA).status_code, 409)
        self.assertEqual(self.queued(), [])

    def test_not_media(self):
        self.assertEqual(self.edit(MEDIA).status_code, 409)
        self.assertEqual(self.queued(), [])

    def test_an_empty_edit_is_refused(self):
        # Clearing the text would be a delete, which is a different action we do
        # not offer, and WhatsApp would reject the empty body anyway.
        self.assertEqual(self.edit(MINE, text="   ").status_code, 422)
        self.assertEqual(self.queued(), [])

    def test_re_posting_the_same_action_queues_once(self):
        self.assertEqual(self.edit(MINE).status_code, 200)
        self.assertEqual(self.edit(MINE, text="different").status_code, 200)
        self.assertEqual(self.queued(), [("edit", "hello", "3EB0MINE")])


if __name__ == "__main__":
    unittest.main()

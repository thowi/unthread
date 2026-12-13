#!/usr/bin/env python3
"""What a reaction looks like on the wire (server.py `enqueue_send`, kind="react").

The picker sends a string straight through to WhatsApp, so the spelling matters:
a U+FE0F on an emoji that already draws as one is not a defined variation
sequence, no client can match it, and it arrives as a missing-glyph box. That is
how a green tick reached its recipient as an empty square (feedback #2,
2026-08-24). See emoji_stats.normalize.

    uv run --with pytest pytest test_send_reaction.py
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "react-send@g.us"
TARGET = 1


class ReactionSpellingTest(unittest.TestCase):
    def setUp(self):
        now = int(time.time())
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("wa_send_queue", "emoji_usage", "messages", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'React')", (CHAT,))
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, "
            "ts, text, is_media, is_meta, content_hash) "
            "VALUES (?, ?, '3EB0TGT', 'Alice', 0, ?, 'hi', 0, 0, 'h1')",
            (TARGET, CHAT, now - 60))
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self._n = 0

    def react(self, emoji: str):
        self._n += 1
        return self.client.post(
            f"/api/chats/{CHAT}/send",
            json={"action_id": f"r{self._n}", "kind": "react", "text": emoji,
                  "target_msg_id": TARGET})

    def queued(self) -> str:
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        return conn.execute(
            "SELECT body FROM wa_send_queue ORDER BY rowid DESC LIMIT 1").fetchone()[0]

    def test_a_stray_selector_is_stripped_before_it_goes_out(self):
        self.assertEqual(self.react("✅️").status_code, 200)
        self.assertEqual(self.queued(), "✅")

    def test_a_selector_that_is_needed_is_kept(self):
        self.assertEqual(self.react("❤️").status_code, 200)
        self.assertEqual(self.queued(), "❤️")

    def test_a_text_default_emoji_gains_one(self):
        self.assertEqual(self.react("❤").status_code, 200)
        self.assertEqual(self.queued(), "❤️")

    def test_an_ordinary_emoji_goes_out_untouched(self):
        for e in ("\U0001f44d", "\U0001f44d\U0001f3fd", "\U0001f1e8\U0001f1ed"):
            with self.subTest(e=e):
                self.assertEqual(self.react(e).status_code, 200)
                self.assertEqual(self.queued(), e)

    def test_the_picker_is_ranked_under_the_same_spelling(self):
        """The bump and the wire must agree, or the picker offers back the
        spelling that just went out wrong."""
        self.react("✅️")
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        self.assertEqual(
            [r[0] for r in conn.execute("SELECT emoji FROM emoji_usage")], ["✅"])

    def test_a_non_emoji_is_still_refused(self):
        self.assertEqual(self.react("X").status_code, 422)


if __name__ == "__main__":
    unittest.main()

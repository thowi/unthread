#!/usr/bin/env python3
"""A deleted message disappears from the app (app feedback #22).

The bridge ships both kinds of delete (for everyone, and for me on another
device) as an empty tombstone keyed at the deleted message, see
bridge/shape.go. The upsert must turn that row into a hidden system row.
"""
from __future__ import annotations

import os
import sqlite3
import unittest

import ingest

DB = os.environ["UNTHREAD_DB"]
CHAT = "120363000000000001@g.us"

# The shape bridge/shape.go emits for a revoke or a delete-for-me.
_TOMBSTONE = {"key_id": "K1", "from_me": False, "timestamp": 1_700_000_100,
              "message_type": 0, "meta": True, "media": False}


class MessageDeleteTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        self.conn.execute("DELETE FROM messages")
        self.conn.execute(
            "INSERT OR IGNORE INTO chats (chat_id, chat_type, in_scope) VALUES (?,?,0)",
            (CHAT, "group"))
        self.conn.commit()

    def deleted(self, original: dict) -> tuple:
        base = {"key_id": "K1", "from_me": False, "timestamp": 1_700_000_000,
                "sender": "Carla"}
        ingest.upsert_message(self.conn, CHAT, -1, {**base, **original}, "wa-web")
        ingest.upsert_message(self.conn, CHAT, -1, _TOMBSTONE, "wa-web")
        return self.conn.execute(
            "SELECT is_meta, is_media, text, caption, media_path, ts, sender "
            "FROM messages WHERE msg_id=-1").fetchone()

    def test_a_text_message_is_hidden_and_blanked(self):
        row = self.deleted({"message_type": 0, "meta": False, "media": False,
                            "data": "Gratis abzugeben"})
        self.assertEqual(row, (1, 0, None, None, None, 1_700_000_000, "Carla"))

    def test_an_image_without_caption_is_hidden(self):
        # Same content hash as the tombstone, so only the class change applies.
        row = self.deleted({"message_type": 1, "meta": False, "media": True,
                            "data": "media/1.jpg", "mime": "image/jpeg"})
        self.assertEqual(row[:5], (1, 0, None, None, None))


if __name__ == "__main__":
    unittest.main()

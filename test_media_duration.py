#!/usr/bin/env python3
"""A voice message's length, from the bridge's JSON to the notification body.

The length exists for one reader: The notification, which otherwise says
"Voice message" with nothing after it (app feedback #2). It crosses a wire
between two languages on the way, so the field name is a contract:
bridge/shape.go writes `duration`, ingest.upsert_message reads it.
"""
from __future__ import annotations

import os
import sqlite3
import unittest

import ingest

DB = os.environ["UNTHREAD_DB"]
CHAT = "41790000001@s.whatsapp.net"


def _voice(**over) -> dict:
    """The shape bridge/shape.go emits for a received voice message."""
    return {"key_id": "K1", "from_me": False, "timestamp": 1_700_000_000,
            "message_type": 1, "meta": False, "media": True,
            "data": "media/1.opus", "mime": "audio/ogg; codecs=opus", **over}


class MediaDurationTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        self.conn.execute("DELETE FROM messages")
        self.conn.execute(
            "INSERT OR IGNORE INTO chats (chat_id, chat_type, in_scope) VALUES (?,?,0)",
            (CHAT, "individual"))
        self.conn.commit()

    def stored(self, msg_id=901):
        return self.conn.execute(
            "SELECT media_duration FROM messages WHERE msg_id=?", (msg_id,)).fetchone()[0]

    def test_the_bridge_field_lands_in_the_column(self):
        ingest.upsert_message(self.conn, CHAT, 901, _voice(duration=17), "wa-web")
        self.assertEqual(self.stored(), 17)

    def test_a_message_without_one_stores_null(self):
        ingest.upsert_message(self.conn, CHAT, 901, _voice(), "wa-web")
        self.assertIsNone(self.stored())

    def test_a_later_backup_touch_does_not_blank_it(self):
        """The backup path carries no length. Re-ingesting the same message from
        it must keep what the bridge already captured, or every voice message
        loses its length at the next phone backup."""
        ingest.upsert_message(self.conn, CHAT, 901, _voice(duration=17), "wa-web")
        ingest.upsert_message(
            self.conn, CHAT, 901, _voice(caption="transcribed later"), "ios")
        self.assertEqual(self.stored(), 17)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for scope.py's speaker count.

n_participants decides whether a chat is threaded, and it gets that from message
rows written by three different ingest paths that name the same human three
different ways. When the collapse breaks, nothing errors: A 4-person family chat
just quietly turns into a threaded drill-down. Stdlib unittest so this runs with
plain `python3 test_scope.py` too.

    uv run pytest test_scope.py
"""
from __future__ import annotations

import sqlite3
import unittest

import scope


class TestSpeakerCount(unittest.TestCase):
    """One human, three sender spellings. Laura is in `contacts` under both her
    phone id and her LID (the addressbook sync writes both), which is what lets
    the three rows collapse onto one identity."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE chats (chat_id TEXT PRIMARY KEY, n_participants INTEGER,
                                in_scope INTEGER, is_announce INTEGER);
            CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, chat_id TEXT,
                                   sender TEXT, sender_jid TEXT, from_me INTEGER,
                                   is_meta INTEGER);
            CREATE TABLE contacts (jid_key TEXT PRIMARY KEY, name TEXT);
            INSERT INTO chats VALUES ('c@g.us', NULL, NULL, 0);
            INSERT INTO contacts VALUES ('41780000093', 'Lena Fakename'),
                                        ('66900000002994', 'Lena Fakename');
        """)

    def msg(self, msg_id, sender, sender_jid=None, from_me=0, is_meta=0):
        self.db.execute("INSERT INTO messages VALUES (?,'c@g.us',?,?,?,?)",
                        (msg_id, sender, sender_jid, from_me, is_meta))

    def count(self) -> int:
        self.db.execute(scope._RECOMPUTE_SQL)
        return self.db.execute(
            "SELECT n_participants FROM chats WHERE chat_id = 'c@g.us'").fetchone()[0]

    def test_three_spellings_of_one_human_count_once(self):
        self.msg(1, "Lena Fakename", "41780000093@s.whatsapp.net")  # phone backup
        self.msg(2, "66900000002994", "66900000002994@lid")        # bridge, bare LID
        self.msg(3, "Laura", "66900000002994@lid")                 # bridge, push name
        self.assertEqual(self.count(), 1)

    def test_my_own_messages_add_exactly_one(self):
        self.msg(1, "Lena Fakename", "41780000093@s.whatsapp.net")
        self.msg(2, None, None, from_me=1)
        self.msg(3, None, None, from_me=1)
        self.assertEqual(self.count(), 2)

    def test_distinct_humans_still_count_separately(self):
        self.msg(1, "Lena Fakename", "41780000093@s.whatsapp.net")
        self.msg(2, "Jules Dummy", "4915700000005@s.whatsapp.net")
        self.assertEqual(self.count(), 2)

    def test_unknown_contact_falls_back_to_the_raw_sender(self):
        """No contacts row: The sender string is all we have, so it's the identity."""
        self.msg(1, "12345678901234", "12345678901234@lid")
        self.msg(2, "98765432109876", "98765432109876@lid")
        self.assertEqual(self.count(), 2)

    def test_missing_sender_jid_keys_off_the_sender(self):
        """Backup rows predate sender_jid. A bare-id sender still resolves."""
        self.msg(1, "66900000002994", None)
        self.msg(2, "Lena Fakename", None)
        self.assertEqual(self.count(), 1)

    def test_system_events_are_not_speakers(self):
        self.msg(1, "Lena Fakename", "41780000093@s.whatsapp.net")
        self.msg(2, "Someone Who Only Joined", None, is_meta=1)
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()

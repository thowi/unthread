#!/usr/bin/env python3
"""Tests for the chat display title: The own-number placeholder must never win.

WhatsApp's history sync names a 1:1 after its formatted phone number when the
linked device has no name for it. That looks like a real name to an upsert, and
on 2026-07-31 it had silently replaced 80 chats' real contact names. Both ends of
the fix are covered here: ingest.py refuses to store it, and server.py resolves
past it to the contact.

    uv run pytest test_chat_name.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

import server
from ingest import _is_own_number

SCHEMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "db", "schema.sql")


class TestIsOwnNumber(unittest.TestCase):
    def test_formatted_own_number(self):
        self.assertTrue(
            _is_own_number("+41 78 000 00 93", "41780000093@s.whatsapp.net"))

    def test_other_formattings(self):
        for name in ("+62 851-0000-0068", "+6285100000068", "(62) 851 0000 0068"):
            self.assertTrue(_is_own_number(name, "6285100000068@s.whatsapp.net"), name)

    def test_real_name_kept(self):
        self.assertFalse(_is_own_number("Lena Fakename", "41780000093@s.whatsapp.net"))

    def test_someone_elses_number_is_a_name(self):
        # Not this chat's own id, so it's data we shouldn't second-guess.
        self.assertFalse(_is_own_number("+41 79 000 00 00", "41780000093@s.whatsapp.net"))

    def test_empty(self):
        self.assertFalse(_is_own_number(None, "41780000093@s.whatsapp.net"))
        self.assertFalse(_is_own_number("", "41780000093@s.whatsapp.net"))


class TestChatNameSql(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.conn.executescript(f.read())
        self.conn.executemany(
            "INSERT INTO chats (chat_id, name) VALUES (?, ?)", [
                ("41780000093@s.whatsapp.net", "+41 78 000 00 93"),  # poisoned
                ("41799999999@s.whatsapp.net", "+41 79 999 99 99"),  # no contact
                ("41755555555@s.whatsapp.net", "Real Name"),
                ("41766666666@s.whatsapp.net", None),
                ("123-456@g.us", "+41 78 000 00 93"),                # group
            ])
        self.conn.executemany(
            "INSERT INTO contacts (jid_key, name) VALUES (?, ?)", [
                ("41780000093", "Lena Fakename"), ("41766666666", "Bridge Only"),
            ])

    def title(self, chat_id: str) -> str | None:
        sql = server._chat_name_sql("c")
        return self.conn.execute(
            f"SELECT {sql} FROM chats c WHERE c.chat_id = ?", (chat_id,)).fetchone()[0]

    def test_own_number_resolves_to_contact(self):
        self.assertEqual(self.title("41780000093@s.whatsapp.net"), "Lena Fakename")

    def test_real_name_wins(self):
        self.assertEqual(self.title("41755555555@s.whatsapp.net"), "Real Name")

    def test_null_name_resolves_to_contact(self):
        self.assertEqual(self.title("41766666666@s.whatsapp.net"), "Bridge Only")

    def test_own_number_kept_when_no_contact(self):
        # Better than a raw JID: It's still how WhatsApp itself labels the chat.
        self.assertEqual(self.title("41799999999@s.whatsapp.net"), "+41 79 999 99 99")

    def test_group_name_untouched(self):
        self.assertEqual(self.title("123-456@g.us"), "+41 78 000 00 93")


if __name__ == "__main__":
    unittest.main()

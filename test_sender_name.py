#!/usr/bin/env python3
"""Whose message is this (`_sender_name_sql`, server.py).

`messages.sender` holds the PUSH name: What the sender calls themselves ("bea")
- while the address book holds what I call them ("Barbara Mockson"). WhatsApp
shows the second. We showed the first, on 37,938 messages. These pin the order,
and that every surface reads the same rule: The feed, the search hits, the thread
card's participants, the chat list's preview line.

    uv run --with pytest pytest test_sender_name.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "names@g.us"


class SenderNameTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        for t in ("message_triage", "messages", "threads", "chats", "contacts"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope, n_members) "
            "VALUES (?, 'Names', 0, 4)", (CHAT,))
        self.conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def contact(self, jid_key, name):
        self.conn.execute(
            "INSERT INTO contacts (jid_key, name) VALUES (?, ?)", (jid_key, name))
        self.conn.commit()

    def msg(self, msg_id, sender, sender_jid=None, text="hallo"):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, from_me, sender, sender_jid, "
            "ts, text, is_meta, content_hash) VALUES (?, ?, 0, ?, ?, ?, ?, 0, ?)",
            (msg_id, CHAT, sender, sender_jid, 1_700_000_000 + msg_id, text,
             f"h{msg_id}"))
        self.conn.commit()

    def senders(self):
        r = self.client.get(f"/api/chats/{CHAT}/messages")
        self.assertEqual(r.status_code, 200)
        return [m["sender"] for m in r.json()["messages"]]


class TestResolution(SenderNameTest):
    def test_the_address_book_beats_the_push_name(self):
        self.contact("41200000003369", "Barbara Mockson")
        self.msg(1, "bea", "41200000003369@lid")
        self.assertEqual(self.senders(), ["Barbara Mockson"])

    def test_a_phone_jid_resolves_too(self):
        self.contact("41798887766", "Marco Stubbs")
        self.msg(1, "mst", "41798887766@s.whatsapp.net")
        self.assertEqual(self.senders(), ["Marco Stubbs"])

    def test_an_unknown_jid_keeps_the_push_name(self):
        self.msg(1, "bea", "41200000003369@lid")
        self.assertEqual(self.senders(), ["bea"])

    def test_a_bare_id_sender_still_resolves_without_a_jid(self):
        # The old rule, which the new join must not displace: Pre-bridge rows
        # carry no sender_jid, and `sender` is itself the id.
        self.contact("41791234567", "Alex Example")
        self.msg(1, "41791234567", None)
        self.assertEqual(self.senders(), ["Alex Example"])

    def test_nothing_known_leaves_the_sender_as_stored(self):
        self.msg(1, "41797000111", None)
        self.assertEqual(self.senders(), ["41797000111"])


class TestEverySurfaceAgrees(SenderNameTest):
    def setUp(self):
        super().setUp()
        self.contact("41200000003369", "Barbara Mockson")
        self.msg(1, "bea", "41200000003369@lid", "Schlüssel im Briefkasten")

    def test_search_hits(self):
        r = self.client.get("/api/search", params={"q": "Briefkasten"})
        self.assertEqual([ln["sender"] for h in r.json()["hits"] for ln in h["lines"]],
                         ["Barbara Mockson"])

    def test_the_chat_list_preview_line(self):
        r = self.client.get("/api/chats")
        row = next(c for c in r.json()["chats"] if c["chat_id"] == CHAT)
        self.assertEqual(row["preview_sender"], "Barbara Mockson")

    def test_a_thread_card_names_its_participants(self):
        self.conn.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, n_msgs, "
            "start_ts, end_ts) VALUES (1, ?, 'k1', 1, 1, 2)", (CHAT,))
        self.conn.execute("UPDATE messages SET thread_id = 1")
        self.conn.commit()
        r = self.client.get(f"/api/chats/{CHAT}/messages")
        self.assertEqual(r.json()["threads"][0]["top_senders"],
                         ["Barbara Mockson"])


if __name__ == "__main__":
    unittest.main()

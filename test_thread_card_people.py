#!/usr/bin/env python3
"""Who a thread card names, and in what order (server.py `_top_senders`).

A group thread's three loudest voices are often three strangers, and the card
then says nothing about the one reason I would open it: Someone I actually know
is in there. So the address book sorts first, and the card marks which of the
names came from it.

    uv run --with pytest pytest test_thread_card_people.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "people@g.us"
THREAD = 1


class ThreadCardPeopleTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        for t in ("message_triage", "messages", "threads", "chats", "contacts"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'People', 1)",
            (CHAT,))
        self.conn.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, "
            "end_ts, last_active_ts, n_msgs) VALUES (?, ?, 'k1', 1, 999, 999, 0)",
            (THREAD, CHAT))
        self.conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def contact(self, jid_key, name, source):
        self.conn.execute(
            "INSERT INTO contacts (jid_key, name, source) VALUES (?, ?, ?)",
            (jid_key, name, source))
        self.conn.commit()

    def say(self, sender, times, start):
        """`times` messages from `sender`, so message counts decide the order."""
        self.conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, sender, "
            "ts, text, is_meta, content_hash) VALUES (?, ?, ?, 0, ?, ?, 'hi', 0, ?)",
            [(start + i, CHAT, THREAD, sender, 100 + start + i, f"h{start + i}")
             for i in range(times)])
        self.conn.commit()

    def card(self):
        r = self.client.get(f"/api/chats/{CHAT}/messages")
        self.assertEqual(r.status_code, 200)
        return r.json()["threads"][0]

    def test_the_loudest_speak_first_when_i_know_nobody(self):
        self.say("41790000001", 3, 1)
        self.say("41790000002", 5, 10)
        card = self.card()
        self.assertEqual(card["top_senders"], ["41790000002", "41790000001"])
        self.assertEqual(card["vip_senders"], [])

    def test_the_address_book_outranks_the_message_count(self):
        # Alex says least of the three and would fall off a top-3 by volume.
        self.contact("41790000009", "Alex Example", "addressbook")
        self.say("41790000001", 5, 1)
        self.say("41790000002", 4, 10)
        self.say("41790000003", 3, 20)
        self.say("41790000009", 1, 30)
        card = self.card()
        self.assertEqual(card["top_senders"][0], "Alex Example")
        self.assertEqual(card["vip_senders"], ["Alex Example"])
        # The rest of the card is unchanged: Still three names, still by volume.
        self.assertEqual(card["top_senders"],
                         ["Alex Example", "41790000001", "41790000002"])

    def test_a_push_name_is_not_the_address_book(self):
        """The whole point of the ranking: Push names cover most of the archive,
        so counting them would mark nearly every card and mean nothing."""
        self.contact("41790000001", "bea", "pushname")
        self.contact("41790000002", "Rohan", "groupmember")
        self.say("41790000001", 2, 1)
        self.say("41790000002", 1, 10)
        card = self.card()
        self.assertEqual(card["top_senders"], ["bea", "Rohan"])
        self.assertEqual(card["vip_senders"], [])

    def test_the_count_says_how_many_are_not_shown(self):
        """The card names 3 and n_senders says how many there are, which is what
        the "+N more" on it counts."""
        for i in range(5):
            self.say(f"4179000000{i}", 1, 10 * i + 1)
        card = self.card()
        self.assertEqual(len(card["top_senders"]), 3)
        self.assertEqual(card["n_senders"], 5)


if __name__ == "__main__":
    unittest.main()

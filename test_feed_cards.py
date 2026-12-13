#!/usr/bin/env python3
"""The thread cards the conversation feed hangs off its messages (server.py
`chat_messages` + `_thread_card_select`).

A card stands in FRONT of its thread's messages: They leave the feed and the
card is all you see of them. So its tally has to be the tally of what the
current lens shows, or the card claims 6 messages over a feed showing 3 and a
drill-down showing 3 (which is what it did until 2026-08-14).

    uv run --with pytest pytest test_feed_cards.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "cards@g.us"
THREAD = 1
# Six messages: The older three are Alice's and get marked done, the newer three
# are Bob's and stay open. So the lens changes BOTH halves of the card's line,
# the count and the people, and a wrong one can't hide behind a right one.
DONE_IDS = [1, 2, 3]
OPEN_IDS = [4, 5, 6]


class FeedCardTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("message_triage", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        # in_scope=1: Only a threaded chat has cards in its feed at all.
        conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Cards', 1)",
            (CHAT,))
        conn.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, "
            "end_ts, last_active_ts, n_msgs) VALUES (?, ?, 'k1', 1001, 1006, "
            "1006, 6)", (THREAD, CHAT))
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, thread_id, sender, from_me, "
            "ts, text, is_meta, content_hash) VALUES (?, ?, ?, ?, 0, ?, ?, 0, ?)",
            [(i, CHAT, THREAD, "Alice" if i in DONE_IDS else "Bob", 1000 + i,
              f"message {i}", f"h{i}") for i in DONE_IDS + OPEN_IDS])
        conn.executemany(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 500)",
            [(i,) for i in DONE_IDS])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def feed(self, **params):
        r = self.client.get(f"/api/chats/{CHAT}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def card(self, **params):
        page = self.feed(**params)
        cards = [t for t in page["threads"] if t["thread_id"] == THREAD]
        self.assertEqual(len(cards), 1, "the feed should carry exactly one card")
        return cards[0], page

    def test_card_counts_what_the_feed_shows(self):
        card, page = self.card()
        self.assertEqual([m["msg_id"] for m in page["messages"]], OPEN_IDS)
        # The three open ones, not the six the thread holds.
        self.assertEqual(card["n_msgs"], 3)
        self.assertEqual(card["n_msgs"], len(page["messages"]))

    def test_card_credits_only_the_people_still_showing(self):
        card, _ = self.card()
        self.assertEqual(card["top_senders"], ["Bob"])
        self.assertEqual(card["n_senders"], 1)

    def test_the_archived_lens_puts_the_whole_thread_back(self):
        card, page = self.card(include_archived=1)
        self.assertEqual([m["msg_id"] for m in page["messages"]],
                         DONE_IDS + OPEN_IDS)
        self.assertEqual(card["n_msgs"], 6)
        self.assertEqual(sorted(card["top_senders"]), ["Alice", "Bob"])
        self.assertEqual(card["n_senders"], 2)

    def test_nothing_done_means_nothing_withheld(self):
        with sqlite3.connect(DB) as conn:
            conn.execute("DELETE FROM message_triage")
        card, page = self.card()
        self.assertEqual(len(page["messages"]), 6)
        self.assertEqual(card["n_msgs"], 6)
        self.assertEqual(card["n_done"], 0)

    def test_the_card_says_how_much_it_is_holding_back(self):
        """The other half of the split: n_msgs is what the card stands in front
        of, n_done is the rest, and together they are the thread. The feed sizes
        a thread by the sum, so being read down to one message can't demote a
        long thread to a loose bubble."""
        card, _ = self.card()
        self.assertEqual(card["n_done"], 3)
        self.assertEqual(card["n_msgs"] + card["n_done"], 6)

    def test_the_archived_lens_withholds_nothing(self):
        """Off the lens there is no split to report: Everything is on screen."""
        card, _ = self.card(include_archived=1)
        self.assertEqual(card["n_done"], 0)
        self.assertEqual(card["n_msgs"], 6)


# Alice's bare id, the way a group message actually identifies its author.
ALICE_ID = "41791234567"


class VipTest(unittest.TestCase):
    """The crown: Someone from my phone address book speaks in this thread.

    Same six-message shape as above, but Alice is addressed by her bare id (what
    a real group message carries) and her three are the done half, so the lens
    is part of what's under test. A card credits only what it stands in front of,
    and that has to include who is in it."""

    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("message_triage", "messages", "threads", "chats", "contacts"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Vip', 1)",
            (CHAT,))
        conn.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, "
            "end_ts, last_active_ts, n_msgs) VALUES (?, ?, 'k1', 1001, 1006, "
            "1006, 6)", (THREAD, CHAT))
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, thread_id, sender, "
            "sender_jid, from_me, ts, text, is_meta, content_hash) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?, 0, ?)",
            [(i, CHAT, THREAD,
              ALICE_ID if i in DONE_IDS else "Bob",
              f"{ALICE_ID}@s.whatsapp.net" if i in DONE_IDS else None,
              1000 + i, f"message {i}", f"h{i}") for i in DONE_IDS + OPEN_IDS])
        conn.executemany(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 500)",
            [(i,) for i in DONE_IDS])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def card(self, **params):
        r = self.client.get(f"/api/chats/{CHAT}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        cards = [t for t in r.json()["threads"] if t["thread_id"] == THREAD]
        self.assertEqual(len(cards), 1)
        return cards[0]

    def contact(self, source: str):
        with sqlite3.connect(DB) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO contacts (jid_key, name, source) "
                "VALUES (?, 'Alice', ?)", (ALICE_ID, source))

    def test_a_push_name_is_not_a_contact(self):
        # Almost everyone in the archive has one, so it can't be the signal.
        self.contact("pushname")
        self.assertFalse(self.card(include_archived=1)["vip"])

    def test_the_address_book_is(self):
        self.contact("addressbook")
        self.assertTrue(self.card(include_archived=1)["vip"])

    def test_no_contact_row_at_all(self):
        self.assertFalse(self.card(include_archived=1)["vip"])

    def test_the_crown_follows_the_lens(self):
        # Alice is done, so under the open lens she is not in what the card
        # stands in front of, and the card must not promise she is.
        self.contact("addressbook")
        self.assertFalse(self.card()["vip"])
        self.assertTrue(self.card(include_archived=1)["vip"])


class OpenThreadCountTest(unittest.TestCase):
    """`n_threads`: How many conversations in this chat are still open.

    The chat header's own number. It is the WHOLE chat's, unlike `threads` above,
    which only covers the loaded window, so a header on a 5,600-message chat
    can't quietly report the handful of cards that happen to be on screen."""

    THREADS = (1, 2, 3)

    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("thread_mutes", "message_triage", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Counts', 1)",
            (CHAT,))
        # Three threads, two messages each, all open to start with.
        conn.executemany(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, "
            "end_ts, last_active_ts, n_msgs) VALUES (?, ?, ?, ?, ?, ?, 2)",
            [(t, CHAT, f"k{t}", 1000 + t * 10, 1001 + t * 10, 1001 + t * 10)
             for t in self.THREADS])
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, thread_id, sender, from_me, "
            "ts, text, is_meta, content_hash) VALUES (?, ?, ?, 'Bob', 0, ?, ?, "
            "0, ?)",
            [(t * 10 + i, CHAT, t, 1000 + t * 10 + i, f"m{t}.{i}", f"h{t}{i}")
             for t in self.THREADS for i in (0, 1)])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def n_threads(self, chat=CHAT, **params):
        r = self.client.get(f"/api/chats/{chat}/messages", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["n_threads"]

    def test_counts_the_open_ones(self):
        self.assertEqual(self.n_threads(), 3)

    def test_a_thread_marked_done_drops_out(self):
        with sqlite3.connect(DB) as conn:
            conn.executemany(
                "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 500)",
                [(10,), (11,)])
        self.assertEqual(self.n_threads(), 2)

    def test_a_muted_thread_drops_out(self):
        # Mute is the one thread-keyed state, and it hides the thread from every
        # list and count: The header must not still be advertising it.
        with sqlite3.connect(DB) as conn:
            # Keyed by stable_key, not thread_id: See server._muted_sql.
            conn.execute(
                "INSERT INTO thread_mutes (stable_key, muted_at) VALUES ('k2', 500)")
        self.assertEqual(self.n_threads(), 2)

    def test_the_window_does_not_change_it(self):
        # One message loaded, still three open threads: The number describes the
        # chat, not the page.
        page = self.client.get(
            f"/api/chats/{CHAT}/messages", params={"limit": 1}).json()
        self.assertEqual(len(page["messages"]), 1)
        self.assertEqual(page["n_threads"], 3)

    def test_an_unthreaded_chat_reports_none(self):
        with sqlite3.connect(DB) as conn:
            conn.execute("UPDATE chats SET in_scope = 0 WHERE chat_id = ?", (CHAT,))
        self.assertEqual(self.n_threads(), 0)


if __name__ == "__main__":
    unittest.main()

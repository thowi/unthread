#!/usr/bin/env python3
"""Paging a chat's history (`GET /api/chats/{id}/messages`, server.py).

The feed shows one window at a time and walks backwards, so these pin the two
things that makes possible: Windows tile the chat without gaps or repeats, and
`at` finds the window holding one message however deep it is. Deep history was
unreachable until this existed: The app only ever fetched the newest hundred.

    uv run --with pytest pytest test_chat_paging.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "paging@g.us"
N = 250                               # more than one window, whatever the limit


class ChatPagingTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("message_triage", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Paging', 0)",
            (CHAT,))
        # msg_id i at ts 1000+i, so id order and time order agree and rank r
        # (0 = newest) is message N - r.
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
            "content_hash) VALUES (?, ?, 0, ?, ?, 0, ?)",
            [(i, CHAT, 1000 + i, f"msg {i}", f"h{i}") for i in range(1, N + 1)])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def window(self, **params):
        r = self.client.get(f"/api/chats/{CHAT}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def ids(self, page):
        return [m["msg_id"] for m in page["messages"]]


class TestWindows(ChatPagingTest):
    def test_first_window_is_the_newest_messages(self):
        page = self.window(limit=10)
        self.assertEqual(self.ids(page), list(range(241, 251)))  # chronological
        self.assertEqual(page["offset"], 0)
        self.assertEqual(page["n_msgs"], N)

    def test_offset_walks_backwards_without_gaps(self):
        seen = []
        for offset in range(0, N, 10):
            seen = self.ids(self.window(limit=10, offset=offset)) + seen
        self.assertEqual(seen, list(range(1, N + 1)))

    def test_last_window_is_short_and_has_nothing_after_it(self):
        page = self.window(limit=100, offset=200)
        self.assertEqual(self.ids(page), list(range(1, 51)))
        # What the client pages on: This window ends at the chat's total, so
        # there is no older one to ask for.
        self.assertEqual(page["offset"] + len(page["messages"]), page["n_msgs"])


class TestAnchor(ChatPagingTest):
    def test_at_centres_the_window_on_the_message(self):
        page = self.window(limit=10, at=100)
        self.assertIn(100, self.ids(page))
        # 150 messages are newer than 100, less half a window of context.
        self.assertEqual(page["offset"], 145)
        self.assertEqual(self.ids(page), list(range(96, 106)))

    def test_at_overrides_a_passed_offset(self):
        self.assertEqual(self.window(limit=10, offset=0, at=100)["offset"], 145)

    def test_at_near_the_newest_end_does_not_page_past_it(self):
        page = self.window(limit=10, at=N)
        self.assertEqual(page["offset"], 0)
        self.assertIn(N, self.ids(page))

    def test_unknown_message_falls_back_to_the_newest_window(self):
        page = self.window(limit=10, at=999999)
        self.assertEqual(page["offset"], 0)
        self.assertEqual(self.ids(page), list(range(241, 251)))


class TestAnchorOutranksTheLens(ChatPagingTest):
    """Naming one message by id beats the open lens, for that message only.

    A bookmark or an interest hit on something since marked done is the case
    where the two disagree, and losing it means the link silently lands at the
    newest end with nothing highlighted."""

    def setUp(self):
        super().setUp()
        with sqlite3.connect(DB) as conn:
            # 100 is done, and something newer is too, so the chat has a cutoff
            # and the lens is actually engaged.
            conn.executemany(
                "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 1)",
                [(100,), (200,)])

    def test_the_lens_still_hides_the_rest(self):
        page = self.window(limit=10, at=100)
        self.assertNotIn(200, self.ids(page))
        self.assertEqual(page["n_done"], 2)

    def test_the_named_message_comes_back_anyway(self):
        page = self.window(limit=10, at=100)
        self.assertIn(100, self.ids(page))

    def test_and_is_still_hidden_when_nobody_asked_for_it(self):
        self.assertNotIn(100, self.ids(self.window(limit=10, at=101)))

    def test_a_message_from_another_chat_cannot_be_fished_out(self):
        with sqlite3.connect(DB) as conn:
            conn.execute(
                "INSERT INTO chats (chat_id, name) VALUES ('other@g.us', 'Other')")
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, "
                "is_meta, content_hash) VALUES (9001, 'other@g.us', 0, 9000, "
                "'not yours', 0, 'hx')")
        self.assertNotIn(9001, self.ids(self.window(limit=10, at=9001)))

    def test_the_thread_view_obeys_the_same_rule(self):
        # A thread renders whole rather than in windows, but the lens is the
        # same one and a saved message inside a thread is the same link.
        with sqlite3.connect(DB) as conn:
            conn.execute(
                "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, "
                "end_ts, last_active_ts, n_msgs) VALUES (7, ?, 'k7', 1000, 2000, "
                "2000, 3)", (CHAT,))
            conn.execute(
                "UPDATE messages SET thread_id = 7 WHERE msg_id IN (100, 101, 200)")

        def thread_ids(**params):
            r = self.client.get("/api/threads/7", params=params)
            self.assertEqual(r.status_code, 200, r.text)
            return [m["msg_id"] for m in r.json()["messages"]]

        self.assertNotIn(100, thread_ids())            # done, and unasked for
        self.assertIn(100, thread_ids(at=100))         # done, but named
        self.assertNotIn(200, thread_ids(at=100))      # the rest stay hidden


if __name__ == "__main__":
    unittest.main()

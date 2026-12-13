#!/usr/bin/env python3
"""My own reply must not reopen a chat I had finished (fixed 2026-09-20).

The narrow case that broke it: A busy group where everything is marked done, and
then I write the next message. It starts a NEW thread, and that thread holds one
message, mine. Asked whether anybody else speaks, the thread said no and fell to
the notes-to-self half, where my own messages ARE the activity. So:

  * the chat sat in Open only carrying one thread,
  * the conversation asked the same question at CHAT scope, saw 99 incoming
    messages, answered "done", and bounced straight back out,
  * and the preview line, which back then skipped messages I wrote, had nothing
    left to show, because every incoming message was archived.

Three symptoms, one question asked at the wrong scope. These pin all three.

    uv run --with pytest pytest test_own_reply_triage.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "parking@g.us"
OLD, NEW = 100, 200                   # thread ids: theirs, and the one I start
THEIRS, MINE = 1_000_000, 2_000_000   # message timestamps


def seed():
    """A threaded group, every incoming message marked done, then my reply."""
    conn = sqlite3.connect(DB)
    for t in ("thread_mutes", "message_triage", "messages", "threads", "chats"):
        conn.execute(f"DELETE FROM {t}")
    # in_scope=1: A threaded chat, the shape whose row counts THREADS.
    conn.execute("INSERT INTO chats (chat_id, name, in_scope) VALUES "
                 "(?, 'Parking', 1)", (CHAT,))
    conn.executemany(
        "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts, "
        "last_active_ts, n_msgs) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(OLD, CHAT, "sk-old", THEIRS, THEIRS, THEIRS, 2),
         (NEW, CHAT, "sk-new", MINE, MINE, MINE, 1)])
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, text, "
        "is_meta, content_hash) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
        [(1, CHAT, OLD, 0, THEIRS - 60, "who has a space?", "h1"),
         (2, CHAT, OLD, 0, THEIRS, "space 70 is free", "h2"),
         (3, CHAT, NEW, 1, MINE, "what does a wallbox cost?", "h3")])
    # Everything they wrote is done. My own message is not, and never will be:
    # nothing marks my own sends.
    conn.executemany(
        "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 5000)",
        [(1,), (2,)])
    conn.commit()
    return conn


class OwnReplyTest(unittest.TestCase):
    def setUp(self):
        self.conn = seed()
        self.addCleanup(self.conn.close)
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def row(self) -> dict:
        r = self.client.get("/api/chats")
        r.raise_for_status()
        return next(c for c in r.json()["chats"] if c["chat_id"] == CHAT)

    def test_my_new_thread_is_not_a_notes_to_self_scope(self):
        """The fix itself: Who is in the conversation is a fact about the CHAT,
        so a thread holding only my message inherits that answer."""
        self.assertEqual(self.row()["n_threads"], 0)

    def test_the_row_and_the_conversation_agree_the_chat_is_done(self):
        """The disagreement was the bounce. The list said come in, the
        conversation said you are done here and sent you back."""
        self.assertTrue(self.row()["archived"])
        r = self.client.get(f"/api/chats/{CHAT}/messages")
        r.raise_for_status()
        self.assertFalse(r.json()["has_open"])

    def test_the_preview_is_my_own_reply(self):
        """The newest message in the chat is mine, so that is the line. It used
        to skip mine, find every incoming message archived, and print the "·"
        placeholder over a chat somebody had written a page in."""
        row = self.row()
        self.assertEqual(row["preview"], "what does a wallbox cost?")
        self.assertTrue(row["preview_from_me"])

    def test_their_next_message_reopens_the_chat(self):
        """The other direction, so the fix can't be "call everything done"."""
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, "
            "text, is_meta, content_hash) VALUES (4, ?, ?, 0, ?, 'about 40 a "
            "month', 0, 'h4')", (CHAT, NEW, MINE + 60))
        self.conn.commit()
        row = self.row()
        self.assertEqual(row["n_threads"], 1)
        self.assertFalse(row["archived"])
        self.assertEqual(row["preview"], "about 40 a month")

    def test_a_chat_only_i_write_in_still_lists_itself(self):
        """Notes-to-self, the case the exception exists for. Same shape as the
        thread above, one scope up, and this one must stay open."""
        self.conn.execute("DELETE FROM messages WHERE from_me = 0")
        self.conn.execute("DELETE FROM message_triage")
        self.conn.commit()
        self.assertEqual(self.row()["n_threads"], 1)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""refine_gate.py: A chat is re-refined iff something about it actually moved.

    uv run python -m unittest test_refine_gate
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import refine_gate

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT = "a@g.us"


class RefineGateTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        fd, self.snap = tempfile.mkstemp()
        os.close(fd)
        self.db.execute("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)", (CHAT,))
        self.msg(1)
        self.db.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts,"
            " last_active_ts, n_msgs, method) VALUES (1,?, 'k1',0,1,1,1,'daywindow')",
            (CHAT,))

    def tearDown(self):
        self.db.close()
        os.unlink(self.snap)

    def msg(self, msg_id: int):
        self.db.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_meta,"
            " is_media, text, source, ingested_at) "
            "VALUES (?,?,?,0,?,0,0,'hi','ios','2026-08-02 12:00:00')",
            (msg_id, CHAT, f"m{msg_id}", msg_id))

    def begin(self) -> list[str]:
        csv = refine_gate.begin(self.db, self.snap)
        return [c for c in csv.split(",") if c]

    def settle(self):
        """A successful refine: Begin (snapshot) then commit."""
        self.begin()
        refine_gate.commit(self.db, self.snap)

    # -------------------------------------------------------------------------
    def test_unrecorded_chat_is_changed(self):
        self.assertEqual(self.begin(), [CHAT])

    def test_settled_chat_is_skipped(self):
        self.settle()
        self.assertEqual(self.begin(), [])

    def test_new_message_reopens_the_chat(self):
        self.settle()
        self.msg(2)
        self.assertEqual(self.begin(), [CHAT])

    def test_commit_is_the_pre_run_snapshot(self):
        # A sync landing mid-refine (after begin, before commit) must not be
        # marked processed: The committed sigs are the ones captured at begin.
        self.begin()
        self.msg(2)
        refine_gate.commit(self.db, self.snap)
        self.assertEqual(self.begin(), [CHAT])

    def test_entering_scope_without_new_messages(self):
        self.settle()
        self.db.execute("DELETE FROM threads")  # in scope, messages, no threads
        self.assertEqual(self.begin(), [CHAT])

    def test_leaving_scope_with_threads_left_behind(self):
        self.settle()
        self.db.execute("UPDATE chats SET in_scope = 0")
        self.assertEqual(self.begin(), [CHAT])  # so thread.py's scoped sweep runs

    def test_out_of_scope_and_thread_free_is_ignored(self):
        self.settle()
        self.db.execute("DELETE FROM messages")   # then drop the thread too
        self.db.execute("DELETE FROM threads")
        self.db.execute("UPDATE chats SET in_scope = 0")
        self.assertEqual(self.begin(), [])


if __name__ == "__main__":
    unittest.main()

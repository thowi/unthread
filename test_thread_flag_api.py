#!/usr/bin/env python3
"""Flagging a badly disentangled thread (server.flag_thread + thread_flags).

The flag is a complaint about a CUT, and the next pipeline run re-cuts every
thread. So the row has to be a snapshot: These tests pin that it records the
message ids as they were, and that it survives the thread it named going away,
which is exactly the state anyone reading these flags will find them in.

    uv run --with pytest pytest test_thread_flag_api.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "g1@g.us"


def reset_db():
    conn = sqlite3.connect(DB)
    for t in ("thread_flags", "message_triage", "messages", "threads", "chats"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute(
        "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Team', 1)", (CHAT,))
    conn.commit()
    return conn


def add_thread(conn, thread_id, msg_ids, label="Lunch plans", ts0=1000):
    conn.execute(
        "INSERT INTO threads (thread_id, chat_id, stable_key, label, start_ts, "
        "end_ts, last_active_ts, n_msgs) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (thread_id, CHAT, f"k{thread_id}", label, ts0, ts0 + len(msg_ids),
         ts0 + len(msg_ids), len(msg_ids)))
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, text, "
        "is_meta, content_hash) VALUES (?, ?, ?, 0, ?, ?, 0, ?)",
        [(m, CHAT, thread_id, ts0 + i, f"message {m}", f"h{m}")
         for i, m in enumerate(msg_ids)])
    conn.commit()


class ThreadFlagApiTest(unittest.TestCase):
    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def flags(self):
        return self.conn.execute(
            "SELECT thread_id, chat_id, label, msg_ids, reason FROM thread_flags "
            "ORDER BY id").fetchall()

    def test_flagging_records_the_reason_and_the_cut(self):
        add_thread(self.conn, 1, [1, 2, 3])
        r = self.client.post("/api/threads/1/flag",
                             json={"reason": "the last two are a different chat"})
        self.assertEqual(r.status_code, 200)

        (thread_id, chat_id, label, msg_ids, reason), = self.flags()
        self.assertEqual((thread_id, chat_id, label), (1, CHAT, "Lunch plans"))
        self.assertEqual(json.loads(msg_ids), [1, 2, 3])
        self.assertEqual(reason, "the last two are a different chat")

    def test_the_snapshot_outlives_the_thread_it_named(self):
        """The reason msg_ids is stored at all: A re-cut can retire this
        thread_id entirely, and the flag still has to say what was complained
        about."""
        add_thread(self.conn, 1, [1, 2])
        self.client.post("/api/threads/1/flag", json={"reason": "split wrong"})

        self.conn.execute("UPDATE messages SET thread_id = 9 WHERE thread_id = 1")
        self.conn.execute("DELETE FROM threads WHERE thread_id = 1")
        self.conn.commit()

        (_, _, _, msg_ids, reason), = self.flags()
        self.assertEqual(json.loads(msg_ids), [1, 2])
        self.assertEqual(reason, "split wrong")

    def test_flagging_twice_files_two_complaints(self):
        """They are observations, not a state: A second look is worth its own
        row, not an overwrite of the first."""
        add_thread(self.conn, 1, [1])
        self.client.post("/api/threads/1/flag", json={"reason": "first"})
        self.client.post("/api/threads/1/flag", json={"reason": "second"})
        self.assertEqual([f[4] for f in self.flags()], ["first", "second"])

    def test_an_empty_reason_is_rejected(self):
        """A flag with nothing to read says only that some thread was off."""
        add_thread(self.conn, 1, [1])
        r = self.client.post("/api/threads/1/flag", json={"reason": "   "})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.flags(), [])

    def test_unknown_thread_404s(self):
        r = self.client.post("/api/threads/999/flag", json={"reason": "nope"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.flags(), [])


if __name__ == "__main__":
    unittest.main()

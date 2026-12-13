#!/usr/bin/env python3
"""summarize_threads: Pay for open threads, take archived ones only from cache.

    uv run python -m unittest test_summarize_scope
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import summarize_threads

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT = "a@g.us"


class OpenThreadsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.execute("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)", (CHAT,))

    def tearDown(self):
        self.db.close()

    def thread(self, tid: int, archived: bool = False):
        """One thread, one incoming visible message, optionally archived."""
        self.db.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts,"
            " last_active_ts, n_msgs, method) "
            "VALUES (?,?,?,0,1,1,1,'daywindow')", (tid, CHAT, f"k{tid}"))
        self.db.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_meta,"
            " is_media, text, source, ingested_at, thread_id) "
            "VALUES (?,?,?,0,1,0,0,'hi','ios','2026-08-20 12:00:00',?)",
            (tid, CHAT, f"m{tid}", tid))
        if archived:
            self.db.execute(
                "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 1)", (tid,))

    # -------------------------------------------------------------------------
    def test_open_and_archived_are_split(self):
        self.thread(1)
        self.thread(2, archived=True)
        self.assertEqual(summarize_threads.open_threads(self.db), {1})

    def test_snoozed_thread_counts_as_open(self):
        self.thread(1)
        self.db.execute("INSERT INTO message_triage (msg_id, snoozed_until) "
                        "VALUES (1, strftime('%s','now') + 3600)")
        self.assertEqual(summarize_threads.open_threads(self.db), {1})

    def test_every_in_scope_thread_is_still_a_candidate(self):
        """The split is applied to the paid misses, not to the candidates: An
        archived thread must still pick up a free cached summary."""
        self.thread(1)
        self.thread(2, archived=True)
        self.assertEqual(
            set(summarize_threads.candidate_threads(self.db, 1, None)), {1, 2})


class CachedTest(unittest.TestCase):
    """A model switch keeps each thread's summary until its messages change. A
    prompt change does not: Its summaries follow a different spec."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.db.executescript(f.read())

    def tearDown(self):
        self.db.close()

    def store(self, model, ver, gist):
        self.db.execute(
            "INSERT INTO llm_artifacts (scope, scope_id, kind, model, prompt_ver, "
            "input_hash, output) VALUES ('thread', 'h', 'summary', ?, ?, 'h', ?)",
            (model, ver, f'{{"gist": "{gist}", "recap": "r"}}'))

    def test_another_models_summary_under_this_prompt_is_kept(self):
        self.store("old-model", summarize_threads.SUMMARY_PROMPT_VER, "old")
        self.assertEqual(summarize_threads._cached(self.db, "h"), ("old", "r"))

    def test_the_current_models_summary_wins(self):
        self.store(summarize_threads.SUMMARY_MODEL,
                   summarize_threads.SUMMARY_PROMPT_VER, "mine")
        self.store("old-model", summarize_threads.SUMMARY_PROMPT_VER, "old")
        self.assertEqual(summarize_threads._cached(self.db, "h"), ("mine", "r"))

    def test_a_summary_under_another_prompt_is_a_miss(self):
        self.store(summarize_threads.SUMMARY_MODEL, "v0", "stale")
        self.assertIsNone(summarize_threads._cached(self.db, "h"))


class WriteLockTest(unittest.TestCase):
    """The paid call runs with no open transaction, so the server can write."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db = sqlite3.connect(self.path)
        with open(SCHEMA) as f:
            db.executescript(f.read())
        db.execute("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)", (CHAT,))
        for tid in (1, 2):
            db.execute(
                "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts,"
                " end_ts, last_active_ts, n_msgs, method) "
                "VALUES (?,?,?,0,1,1,1,'daywindow')", (tid, CHAT, f"k{tid}"))
            db.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts,"
                " is_meta, is_media, text, source, ingested_at, thread_id) "
                "VALUES (?,?,?,0,1,0,0,?,'ios','2026-08-20 12:00:00',?)",
                (tid, CHAT, f"m{tid}", f"hi {tid}", tid))
        # Thread 1 is a cache hit, so the free pass writes before the paid call.
        ih = summarize_threads._hash(summarize_threads.thread_messages(db, 1))
        summarize_threads._store_cache(db, ih, "cached", "r")
        db.commit()
        db.close()

    def tearDown(self):
        os.remove(self.path)

    def test_db_is_writable_during_the_paid_call(self):
        writable = []

        def summarize_one(*_args):
            other = sqlite3.connect(self.path, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
                writable.append(True)
            except sqlite3.OperationalError:
                writable.append(False)
            finally:
                other.close()
            return "paid", "r"

        argv = ["summarize_threads", "--db", self.path, "--min-msgs", "1"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(summarize_threads, "summarize_one", summarize_one), \
                mock.patch.object(summarize_threads.llm_provider, "make_client"), \
                mock.patch.object(summarize_threads.genai_usage, "log_report"):
            self.assertEqual(summarize_threads.main(), 0)
        self.assertEqual(writable, [True])
        db = sqlite3.connect(self.path)
        summaries = dict(db.execute("SELECT thread_id, summary FROM threads"))
        db.close()
        self.assertEqual(summaries, {1: "cached", 2: "paid"})


if __name__ == "__main__":
    unittest.main()

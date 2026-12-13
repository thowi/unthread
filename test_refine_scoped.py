#!/usr/bin/env python3
"""Scoped (--chats) refine steps: Exact within the scope, blind outside it.

The live sync path re-cuts ONLY the touched chats to day-windows and then runs
disentangle + merge on just those (refine_scoped.sh). That is only correct
because neither step crosses chats, and only possible because merge_threads'
"already merged" precondition guard is scoped too: Other chats legitimately
hold merged threads between nightly refines, and they must not block a scoped
run. These tests pin both properties.

    uv run python -m unittest test_refine_scoped
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from config import EMBED_DIM
from disentangle import busy_days

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT_A = "a@g.us"
CHAT_B = "b@g.us"


def _vec(seed: int) -> bytes:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(EMBED_DIM).astype("<f4")
    return (v / np.linalg.norm(v)).tobytes()


class ScopedMergeTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = sqlite3.connect(self.path)
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.executemany("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)",
                            [(CHAT_A,), (CHAT_B,)])
        self._next = 1
        # Chat A: Two day-windows two days apart with IDENTICAL vectors, a
        # certain merge (cosine 1 >= tau, well inside the 7-day window).
        self.thread(1, CHAT_A, n=6, day=0, seed=1)
        self.thread(2, CHAT_A, n=6, day=2, seed=1)
        # Chat B: Already carries a merged thread, as any untouched chat does
        # between the nightly refines, plus a plain day-window for busy_days.
        self.thread(3, CHAT_B, n=6, day=0, seed=2, method="merged")
        self.thread(4, CHAT_B, n=6, day=10, seed=3)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def thread(self, tid, chat_id, n, day, seed, method="daywindow"):
        base = day * 86400
        self.db.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts,"
            " last_active_ts, n_msgs, method) VALUES (?,?,?,?,?,?,?,?)",
            (tid, chat_id, f"k{tid}", base, base + n, base + n, n, method))
        for i in range(n):
            self.db.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                " is_meta, is_media, text, source, thread_id) "
                "VALUES (?,?,?,0,?,0,0,?,'ios',?)",
                (self._next, chat_id, f"m{self._next}", base + i, f"msg {i}", tid))
            self._next += 1
        self.db.execute(
            "INSERT INTO thread_embeddings (thread_id, model, dim, vector) "
            "VALUES (?, 'test', ?, ?)", (tid, EMBED_DIM, _vec(seed)))

    def run_merge(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, os.path.join(HERE, "merge_threads.py"),
             "--db", self.path, *args],
            capture_output=True, text=True)

    # -------------------------------------------------------------------------
    def test_scoped_merge_ignores_other_chats_merged_threads(self):
        # Unscoped: Chat B's merged thread trips the precondition guard.
        self.assertEqual(self.run_merge().returncode, 1)
        # Scoped to A: Proceeds, and A's two day-windows become one leader.
        r = self.run_merge("--chats", CHAT_A)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = dict(self.db.execute(
            "SELECT thread_id, method FROM threads WHERE chat_id=?", (CHAT_A,)))
        self.assertEqual(rows, {1: "merged"})
        self.assertEqual(self.db.execute(
            "SELECT COUNT(DISTINCT thread_id) FROM messages WHERE chat_id=?",
            (CHAT_A,)).fetchone()[0], 1)

    def test_scoped_merge_leaves_other_chats_untouched(self):
        self.run_merge("--chats", CHAT_A)
        kept = self.db.execute(
            "SELECT method, n_msgs FROM threads WHERE thread_id=3").fetchone()
        self.assertEqual(kept, ("merged", 6))

    def test_busy_days_scoping(self):
        # Both chats' threads clear a floor of 5. A scoped query sees only A's.
        all_days = busy_days(self.db, 5, None)
        self.assertEqual({c for _t, c in all_days}, {CHAT_A, CHAT_B})
        scoped = busy_days(self.db, 5, None, [CHAT_A])
        self.assertEqual({c for _t, c in scoped}, {CHAT_A})


if __name__ == "__main__":
    unittest.main()

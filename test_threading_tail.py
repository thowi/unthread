#!/usr/bin/env python3
"""The thin tail of small threads must stay reachable, and stay out of topics.

merge_threads used to end by DISSOLVING every post-merge thread under the size
floor: It deleted the thread and set its messages back to thread_id = NULL. A
threaded chat's UI renders threads and nothing else, so those messages became
unreachable by browsing while their chat card went on counting them (chat_stats
counts messages, not threads): 8% of the corpus at the time it was found.

The floor now applies at ONE place, cluster_threads, and means "too thin to place
on the topic map" rather than "delete". These tests pin both halves: Nothing is
ever orphaned, and the tail still doesn't reach the topic layer.

    uv run python -m unittest test_threading_tail
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import numpy as np

import cluster_threads
from config import EMBED_DIM, TOPIC_MIN_MSGS

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT = "c@g.us"


def _vec(seed: int) -> bytes:
    """A deterministic unit vector. Distinct seeds are near-orthogonal at this
    dim, so threads built from different seeds will not merge into each other."""
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(EMBED_DIM).astype("<f4")
    return (v / np.linalg.norm(v)).tobytes()


class TailKeptTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = sqlite3.connect(self.path)
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.execute("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)", (CHAT,))
        self._next = 1
        # Two threads far enough apart in time and content that the merge planner
        # leaves both alone: A big one and a 2-message tail thread.
        self.thread(1, n=6, day=0, seed=1)
        self.thread(2, n=2, day=30, seed=2)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def thread(self, tid: int, n: int, day: int, seed: int) -> None:
        base = day * 86400
        self.db.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts,"
            " last_active_ts, n_msgs, method) VALUES (?,?,?,?,?,?,?,'daywindow')",
            (tid, CHAT, f"k{tid}", base, base + n, base + n, n))
        for i in range(n):
            self.db.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                " is_meta, is_media, text, source, thread_id) "
                "VALUES (?,?,?,0,?,0,0,?,'ios',?)",
                (self._next, CHAT, f"m{self._next}", base + i, f"msg {i}", tid))
            self._next += 1
        self.db.execute(
            "INSERT INTO thread_embeddings (thread_id, model, dim, vector) "
            "VALUES (?, 'test', ?, ?)", (tid, EMBED_DIM, _vec(seed)))

    def run_merge(self):
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "merge_threads.py"), "--db", self.path],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def orphans(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM messages WHERE thread_id IS NULL").fetchone()[0]

    # -------------------------------------------------------------------------
    def test_merge_orphans_nothing(self):
        self.run_merge()
        self.assertEqual(self.orphans(), 0)

    def test_the_small_thread_survives_merge(self):
        self.run_merge()
        kept = self.db.execute(
            "SELECT n_msgs FROM threads WHERE thread_id = 2").fetchone()
        self.assertIsNotNone(kept, "the 2-message thread was dissolved")
        self.assertEqual(kept[0], 2)

    def test_a_thread_under_the_floor_is_not_clustered(self):
        ids, mat = cluster_threads.load_thread_embeddings(self.db)
        self.assertEqual(list(ids), [1])
        self.assertEqual(mat.shape[0], 1)

    def test_the_floor_is_the_only_thing_holding_it_back(self):
        # Grow the tail thread past the floor and it joins the topic layer, with
        # no other change: i.e. nothing else about it is disqualifying.
        self.db.execute("UPDATE threads SET n_msgs = ? WHERE thread_id = 2",
                        (TOPIC_MIN_MSGS,))
        ids, _ = cluster_threads.load_thread_embeddings(self.db)
        self.assertEqual(sorted(ids), [1, 2])


if __name__ == "__main__":
    unittest.main()

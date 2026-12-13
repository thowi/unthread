#!/usr/bin/env python3
"""A reply belongs in the thread of the message it answers.

Nothing in the pipeline read `messages.reply_key_id`, so 13.3% of in-scope
replies sat in a different thread from their parent (a private quality note
item 3). These tests pin the rules that fix it, and the bounds that keep it from
dragging today's message into an 18-month-old thread.

    uv run python -m unittest test_reply_threads
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from reply_threads import _restate, _sweep_orphans, plan_moves

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

DAY = 86400
CAP = 7 * DAY


def _m(msg_id, ts, thread_id, *, key=None, reply=None, stanza=None, chat="c@g.us"):
    return dict(msg_id=msg_id, chat_id=chat, ts=ts, key_id=key or f"K{msg_id}",
                stanza_id=stanza, reply_key_id=reply, thread_id=thread_id)


class PlanMoves(unittest.TestCase):
    def test_a_reply_joins_its_parents_thread(self):
        msgs = [_m(1, 0, 10), _m(2, 60, 20, reply="K1")]
        self.assertEqual(plan_moves(msgs, CAP), {2: 10})

    def test_a_reply_already_in_the_right_thread_does_not_move(self):
        msgs = [_m(1, 0, 10), _m(2, 60, 10, reply="K1")]
        self.assertEqual(plan_moves(msgs, CAP), {})

    def test_a_chain_resolves_in_one_pass(self):
        """A <- B <- C. B moves to A's thread first, so C follows to the same
        one rather than to where B used to sit."""
        msgs = [_m(1, 0, 10), _m(2, 60, 20, reply="K1"), _m(3, 120, 30, reply="K2")]
        self.assertEqual(plan_moves(msgs, CAP), {2: 10, 3: 10})

    def test_a_parent_older_than_the_cap_is_left_alone(self):
        msgs = [_m(1, 0, 10), _m(2, CAP + 1, 20, reply="K1")]
        self.assertEqual(plan_moves(msgs, CAP), {})

    def test_a_parent_exactly_at_the_cap_still_counts(self):
        msgs = [_m(1, 0, 10), _m(2, CAP, 20, reply="K1")]
        self.assertEqual(plan_moves(msgs, CAP), {2: 10})

    def test_a_move_never_crosses_chats(self):
        msgs = [_m(1, 0, 10, chat="a@g.us"), _m(2, 60, 20, reply="K1", chat="b@g.us")]
        self.assertEqual(plan_moves(msgs, CAP), {})

    def test_an_unresolvable_reference_is_ignored(self):
        msgs = [_m(1, 0, 10), _m(2, 60, 20, reply="NOPE")]
        self.assertEqual(plan_moves(msgs, CAP), {})

    def test_a_negative_gap_is_ignored(self):
        """Clock skew would otherwise read as a zero gap and pass the cap free."""
        msgs = [_m(1, 100, 10), _m(2, 40, 20, reply="K1")]
        self.assertEqual(plan_moves(sorted(msgs, key=lambda m: m["ts"]), CAP), {})

    def test_a_second_run_finds_nothing_left_to_do(self):
        msgs = [_m(1, 0, 10), _m(2, 60, 20, reply="K1")]
        moves = plan_moves(msgs, CAP)
        for m in msgs:
            m["thread_id"] = moves.get(m["msg_id"], m["thread_id"])
        self.assertEqual(plan_moves(msgs, CAP), {})


class IdFallbacks(unittest.TestCase):
    """The iOS exporter truncates key_id to 17 chars, so equality alone misses
    a bridge-captured reply pointing at a phone-captured parent."""

    LONG = "3A1D200440AE230F08AD"  # 20 chars, what the bridge records

    def test_stanza_id_resolves_what_key_id_misses(self):
        msgs = [_m(1, 0, 10, key="TRUNCATED17CHARSX", stanza=self.LONG),  # gitleaks:allow
                _m(2, 60, 20, reply=self.LONG)]
        self.assertEqual(plan_moves(msgs, CAP), {2: 10})

    def test_a_17_char_prefix_resolves_the_rest(self):
        msgs = [_m(1, 0, 10, key=self.LONG), _m(2, 60, 20, reply=self.LONG[:17])]
        self.assertEqual(plan_moves(msgs, CAP), {2: 10})

    def test_key_id_wins_over_a_prefix_collision(self):
        """Two parents share a 17-char prefix. An exact key_id match must not be
        overruled by whichever of them the prefix map happened to keep."""
        msgs = [_m(1, 0, 10, key=self.LONG[:17] + "AA"),
                _m(2, 30, 20, key=self.LONG[:17] + "BB"),
                _m(3, 60, 30, reply=self.LONG[:17] + "BB")]
        self.assertEqual(plan_moves(msgs, CAP), {3: 20})


class ThreadBookkeeping(unittest.TestCase):
    """Moving a message restates both threads, and can empty one."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE threads (thread_id INTEGER PRIMARY KEY, chat_id TEXT,
                                  start_ts INTEGER, end_ts INTEGER,
                                  last_active_ts INTEGER, n_msgs INTEGER);
            CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, chat_id TEXT,
                                   ts INTEGER, thread_id INTEGER);
            CREATE TABLE thread_embeddings (thread_id INTEGER PRIMARY KEY
                REFERENCES threads(thread_id), vector BLOB);
            CREATE TABLE thread_topics (thread_id INTEGER PRIMARY KEY
                REFERENCES threads(thread_id), topic_id INTEGER);
            INSERT INTO threads VALUES (10, 'c@g.us', 0, 0, 0, 1),
                                       (20, 'c@g.us', 60, 60, 60, 1);
            INSERT INTO messages VALUES (1, 'c@g.us', 0, 10), (2, 'c@g.us', 60, 20);
            INSERT INTO thread_embeddings VALUES (10, x'00'), (20, x'00');
            INSERT INTO thread_topics VALUES (20, 5);
        """)

    def _move_2_into_10(self):
        self.db.execute("UPDATE messages SET thread_id = 10 WHERE msg_id = 2")

    def test_the_target_thread_grows_to_cover_the_moved_message(self):
        self._move_2_into_10()
        _restate(self.db, {10, 20})
        self.assertEqual(
            self.db.execute("SELECT n_msgs, start_ts, end_ts, last_active_ts "
                            "FROM threads WHERE thread_id=10").fetchone(),
            (2, 0, 60, 60))

    def test_the_emptied_source_thread_is_swept(self):
        self._move_2_into_10()
        self.assertEqual(_sweep_orphans(self.db, {10, 20}), 1)
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT thread_id FROM threads")], [10])

    def test_the_sweep_takes_the_enrichment_rows_with_it(self):
        """thread_embeddings/thread_topics reference threads with no CASCADE, so
        a child left behind trips the foreign key on the next run."""
        self._move_2_into_10()
        _sweep_orphans(self.db, {10, 20})
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM thread_embeddings "
                            "WHERE thread_id=20").fetchone()[0], 0)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM thread_topics "
                            "WHERE thread_id=20").fetchone()[0], 0)

    def test_a_thread_that_kept_a_message_survives(self):
        self.assertEqual(_sweep_orphans(self.db, {10, 20}), 0)


class EndToEnd(unittest.TestCase):
    """The real schema, the real SQL, run as the pipeline runs it. The pure
    tests above cannot catch a wrong column name or a mis-scoped chat filter."""

    A, B = "a@g.us", "b@g.us"

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = sqlite3.connect(self.path)
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.executemany("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)",
                            [(self.A,), (self.B,)])
        # One split reply per chat: msg 2 answers msg 1 but sits in its own thread.
        for i, chat in enumerate((self.A, self.B)):
            base = i * 100
            self.db.executemany(
                "INSERT INTO threads (thread_id, stable_key, chat_id, start_ts, "
                "end_ts, last_active_ts, n_msgs, method) VALUES (?,?,?,?,?,?,1,'merged')",
                [(base + 10, f"k{base}a", chat, 0, 0, 0),
                 (base + 20, f"k{base}b", chat, 60, 60, 60)])
            self.db.executemany(
                "INSERT INTO messages (msg_id, chat_id, key_id, reply_key_id, ts, "
                "from_me, is_meta, is_media, text, thread_id) "
                "VALUES (?,?,?,?,?,0,0,0,'hi',?)",
                [(base + 1, chat, f"K{base}1", None, 0, base + 10),
                 (base + 2, chat, f"K{base}2", f"K{base}1", 60, base + 20)])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def run_step(self, *args):
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "reply_threads.py"),
             "--db", self.path, *args],
            capture_output=True, text=True, cwd=HERE)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stderr

    def thread_of(self, msg_id):
        return self.db.execute(
            "SELECT thread_id FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()[0]

    def test_a_full_pass_moves_every_chats_replies(self):
        self.run_step()
        self.assertEqual(self.thread_of(2), 10)
        self.assertEqual(self.thread_of(102), 110)

    def test_dry_run_changes_nothing(self):
        self.run_step("--dry-run")
        self.assertEqual(self.thread_of(2), 20)

    def test_scoping_leaves_the_other_chat_alone(self):
        self.run_step("--chats", self.A)
        self.assertEqual(self.thread_of(2), 10)
        self.assertEqual(self.thread_of(102), 120)

    def test_the_emptied_thread_is_gone_and_the_target_restated(self):
        self.run_step()
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM threads WHERE thread_id = 20").fetchone())
        self.assertEqual(
            self.db.execute("SELECT n_msgs, end_ts FROM threads WHERE thread_id = 10")
            .fetchone(), (2, 60))

    def test_an_out_of_scope_chat_is_never_touched(self):
        self.db.execute("UPDATE chats SET in_scope = 0 WHERE chat_id = ?", (self.A,))
        self.db.commit()
        self.run_step()
        self.assertEqual(self.thread_of(2), 20)

    def test_running_it_twice_is_a_no_op(self):
        self.run_step()
        self.assertIn("nothing to do", self.run_step())


if __name__ == "__main__":
    unittest.main()

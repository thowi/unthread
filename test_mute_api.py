#!/usr/bin/env python3
"""Thread mute (server.py + db/schema.sql thread_mutes).

Mute is the one triage gesture keyed by THREAD rather than by message, because
it has to cover messages that don't exist yet. These tests pin the two halves of
that bargain:

  * the thing archive can't do: A NEW message must not un-mute the thread,
  * the thing keying by thread costs: The mute rides `stable_key`, so it
    survives the thread being re-cut (a new thread_id under the same key stays
    muted) and lapses if the key itself changes, which is the harmless direction.

Plus the containment rule: One mute must drop the thread out of EVERY list and
count, or the badge and its list disagree.

    uv run --with pytest pytest test_mute_api.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "g1@g.us"


def reset_db():
    conn = sqlite3.connect(DB)
    for t in ("thread_mutes", "message_triage", "messages", "threads", "chats"):
        conn.execute(f"DELETE FROM {t}")
    # in_scope=1 makes it a THREADED chat, which is the only shape that lists
    # threads at all (_thread_chat_threaded).
    conn.execute(
        "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Team', 1)", (CHAT,))
    conn.commit()
    return conn


def add_thread(conn, thread_id, stable_key, msg_ids, ts0=1000):
    """A thread plus its (incoming, visible) messages: The rows that can hold a
    thread open. from_me=0 and non-empty text, so `_VISIBLE_MSG` is true."""
    conn.execute(
        "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts, "
        "last_active_ts, n_msgs) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (thread_id, CHAT, stable_key, ts0, ts0 + len(msg_ids), ts0 + len(msg_ids),
         len(msg_ids)))
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, text, "
        "is_meta, content_hash) VALUES (?, ?, ?, 0, ?, ?, 0, ?)",
        [(m, CHAT, thread_id, ts0 + i, f"message {m}", f"h{m}")
         for i, m in enumerate(msg_ids)])
    conn.commit()


class MuteApiTest(unittest.TestCase):
    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def listed_ids(self, **params):
        """The threads the chat's own feed shows: The list a mute has to clear.

        The conversation feed IS the chat's thread list since the design port:
        it returns the messages and a card for each thread they sit in."""
        r = self.client.get(f"/api/chats/{CHAT}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        return sorted(t["thread_id"] for t in r.json()["threads"])

    def feed_msg_ids(self, **params):
        r = self.client.get(f"/api/chats/{CHAT}/messages", params=params)
        self.assertEqual(r.status_code, 200)
        return sorted(m["msg_id"] for m in r.json()["messages"])

    def n_threads_badge(self):
        """The chat card's unread-thread count: The badge that must not
        disagree with the list."""
        r = self.client.get("/api/chats")
        self.assertEqual(r.status_code, 200)
        row = next((c for c in r.json()["chats"] if c["chat_id"] == CHAT), None)
        return row["n_threads"] if row else 0

    def muted_ids(self):
        r = self.client.get("/api/muted")
        self.assertEqual(r.status_code, 200)
        return [t["thread_id"] for t in r.json()["threads"]]


class TestMuteHides(MuteApiTest):
    def test_mute_removes_the_thread_from_its_chat_list(self):
        add_thread(self.conn, 1, "k1", [1, 2])
        add_thread(self.conn, 2, "k2", [3])
        self.assertEqual(self.listed_ids(), [1, 2])

        self.assertEqual(self.client.post("/api/threads/1/mute").status_code, 200)
        self.assertEqual(self.listed_ids(), [2])
        self.assertEqual(self.muted_ids(), [1])

    def test_mute_takes_the_threads_messages_with_it(self):
        """Card AND messages: A thread too short to earn a card renders as loose
        bubbles, so dropping only the card would leave the muted conversation in
        the feed: Scattered rather than hidden."""
        add_thread(self.conn, 1, "k1", [1, 2])
        add_thread(self.conn, 2, "k2", [3])
        self.assertEqual(self.feed_msg_ids(), [1, 2, 3])

        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.feed_msg_ids(), [3])

    def new_message_arrives(self):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, text, "
            "is_meta, content_hash) VALUES (99, ?, 1, 0, 9999, 'new!', 0, 'h99')",
            (CHAT,))
        self.conn.commit()

    def test_a_new_message_does_not_unmute(self):
        """The whole point of mute, and exactly where archive behaves opposite.

        Asserted on the badge because that is where the two states are
        comparable: A wholly-archived chat still opens on its full history by
        design (_archived_cutoff returns None), so the feed alone can't tell
        archive and mute apart. A muted thread is gone from both."""
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.n_threads_badge(), 0)
        self.assertEqual(self.listed_ids(), [])

        self.new_message_arrives()
        self.assertEqual(self.n_threads_badge(), 0)
        self.assertEqual(self.listed_ids(), [])

    def test_archive_by_contrast_does_resurface(self):
        """Guards the contrast the feature exists for: If this ever matched the
        test above, mute would be a synonym for archive."""
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/archive")
        self.assertEqual(self.n_threads_badge(), 0)

        self.new_message_arrives()
        self.assertEqual(self.n_threads_badge(), 1)
        # And the resurfaced feed opens on what's new, not the whole history.
        self.assertEqual(self.feed_msg_ids(), [99])

    def test_archived_lens_does_not_reveal_muted_threads(self):
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.listed_ids(include_archived="true"), [])
        self.assertEqual(self.feed_msg_ids(include_archived="true"), [])


class TestMuteCounts(MuteApiTest):
    def test_muted_threads_leave_every_count(self):
        add_thread(self.conn, 1, "k1", [1])
        add_thread(self.conn, 2, "k2", [2])
        self.assertEqual(self.client.get("/api/counts").json()["muted"], 0)
        self.assertEqual(self.n_threads_badge(), 2)

        self.client.post("/api/threads/1/mute")
        counts = self.client.get("/api/counts").json()
        self.assertEqual(counts["muted"], 1)
        self.assertEqual(self.n_threads_badge(), 1)

    def test_a_fully_muted_chat_drops_off_the_chat_list(self):
        add_thread(self.conn, 1, "k1", [1])
        self.assertEqual(self.client.get("/api/counts").json()["chats"], 1)
        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.client.get("/api/counts").json()["chats"], 0)


class TestMuteSurvivesRethreading(MuteApiTest):
    def test_mute_follows_the_stable_key_not_the_thread_id(self):
        """A re-cut assigns a new thread_id under the SAME stable_key (threads
        are upserted ON CONFLICT(stable_key)). The mute must carry across, or it
        would silently lapse on the next pipeline run."""
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")

        # Re-cut: Same key, new row id, messages reassigned.
        self.conn.execute("DELETE FROM threads WHERE thread_id = 1")
        add_thread(self.conn, 7, "k1", [])
        self.conn.execute("UPDATE messages SET thread_id = 7 WHERE msg_id = 1")
        self.conn.commit()

        self.assertEqual(self.listed_ids(), [])
        self.assertEqual(self.muted_ids(), [7])

    def test_a_changed_key_lapses_the_mute_rather_than_hiding_the_wrong_thread(self):
        """The tolerated failure. A key change (an older message backfilling in
        moves `earliest msg_id`) loses the mute and the thread RETURNS: Visible
        and one keystroke to redo, never a silent hide."""
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")
        self.conn.execute("UPDATE threads SET stable_key = 'k-new' WHERE thread_id = 1")
        self.conn.commit()

        self.assertEqual(self.listed_ids(), [1])
        # The orphaned row stays put (nothing sweeps it) and is simply dormant.
        self.assertEqual(self.muted_ids(), [])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM thread_mutes").fetchone()[0], 1)


class TestMuteEndpoints(MuteApiTest):
    def test_unmute_returns_the_thread(self):
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.listed_ids(), [])
        self.assertEqual(self.client.delete("/api/threads/1/mute").status_code, 200)
        self.assertEqual(self.listed_ids(), [1])
        self.assertEqual(self.muted_ids(), [])

    def test_muting_twice_keeps_the_first_timestamp(self):
        """The Muted view sorts on muted_at. A re-mute must not jump the row."""
        add_thread(self.conn, 1, "k1", [1])
        self.client.post("/api/threads/1/mute")
        first = self.conn.execute("SELECT muted_at FROM thread_mutes").fetchone()[0]
        self.conn.execute("UPDATE thread_mutes SET muted_at = muted_at - 500")
        self.conn.commit()
        self.client.post("/api/threads/1/mute")
        self.assertEqual(
            self.conn.execute("SELECT muted_at FROM thread_mutes").fetchone()[0],
            first - 500)

    def test_unknown_thread_404s(self):
        self.assertEqual(self.client.post("/api/threads/999/mute").status_code, 404)
        self.assertEqual(self.client.delete("/api/threads/999/mute").status_code, 404)

    def test_a_thread_without_a_stable_key_is_rejected_not_silently_ignored(self):
        self.conn.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key) VALUES (5, ?, NULL)",
            (CHAT,))
        self.conn.commit()
        self.assertEqual(self.client.post("/api/threads/5/mute").status_code, 409)

    def test_muted_view_skips_a_thread_with_nothing_to_render(self):
        """Matches _listed_sql's visible-message guard: A row that would open
        blank has no business being listed anywhere."""
        add_thread(self.conn, 1, "k1", [])
        self.client.post("/api/threads/1/mute")
        self.assertEqual(self.muted_ids(), [])
        self.assertEqual(self.client.get("/api/counts").json()["muted"], 0)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""A chat row must date and preview itself off a message the chat will show.

The conversation hides what you have marked done while anything is still open
(server._ScopeState), so a row reading the raw newest message advertised
something the drill-down then refused to show: "5 days" over a chat whose last
open message was a year old, under a snippet that wasn't in it. See
chat_stats.shown_ts_sql.

    uv run --with pytest pytest test_chat_row_preview.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest

from httpx import ASGITransport, AsyncClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "preview@s.whatsapp.net"
OPEN_TS, DONE_TS, MUTED_TS = 1_000_000, 2_000_000, 3_000_000
THREAD, MUTE_KEY = -771, "sk-preview-muted"


def _conn():
    return sqlite3.connect(DB)


def _wipe(conn) -> None:
    """Marks outlive their messages here: The suite shares one DB and this
    connection has foreign_keys off, so ON DELETE CASCADE never fires."""
    conn.execute(
        "DELETE FROM message_triage WHERE msg_id IN "
        "(SELECT msg_id FROM messages WHERE chat_id = ?)", (CHAT,))
    conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
    conn.execute("DELETE FROM thread_mutes WHERE stable_key = ?", (MUTE_KEY,))
    conn.execute("DELETE FROM threads WHERE thread_id = ?", (THREAD,))


def seed():
    conn = _conn()
    _wipe(conn)
    conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
    conn.execute(
        "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Preview', 0)",
        (CHAT,))
    for msg_id, ts, text in ((-9101, OPEN_TS, "still open"),
                             (-9102, DONE_TS, "already done")):
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, text, "
            "is_meta, source) VALUES (?, ?, ?, 0, ?, ?, 0, 'ios')",
            (msg_id, CHAT, f"kp{-msg_id}", ts, text))
    conn.commit()
    conn.close()


def archive(*msg_ids: int) -> None:
    conn = _conn()
    conn.executemany(
        "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 5000) "
        "ON CONFLICT(msg_id) DO UPDATE SET archived_at = 5000",
        [(m,) for m in msg_ids])
    conn.commit()
    conn.close()


def mute(ts: int, text: str) -> None:
    """Put one message in a thread and mute it."""
    conn = _conn()
    conn.execute("INSERT INTO threads (thread_id, chat_id, stable_key) "
                 "VALUES (?, ?, ?)", (THREAD, CHAT, MUTE_KEY))
    conn.execute(
        "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, text, "
        "thread_id, is_meta, source) VALUES (-9110, ?, 'kp9110', 0, ?, ?, ?, "
        "0, 'ios')", (CHAT, ts, text, THREAD))
    conn.execute("INSERT INTO thread_mutes (stable_key, muted_at) VALUES (?, 1)",
                 (MUTE_KEY,))
    conn.commit()
    conn.close()


def mine(msg_id: int, ts, text: str) -> None:
    conn = _conn()
    conn.execute(
        "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, text, "
        "is_meta, source) VALUES (?, ?, ?, 1, ?, ?, 0, 'ios')",
        (msg_id, CHAT, f"kp{-msg_id}", ts, text))
    conn.commit()
    conn.close()


async def _row() -> dict:
    async with server.app.router.lifespan_context(server.app):
        async with AsyncClient(transport=ASGITransport(app=server.app),
                               base_url="http://t") as c:
            r = await c.get("/api/chats")
            r.raise_for_status()
    return next(x for x in r.json()["chats"] if x["chat_id"] == CHAT)


class ChatRowPreviewTest(unittest.TestCase):
    def setUp(self):
        seed()

    def tearDown(self):
        conn = _conn()
        _wipe(conn)
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.commit()
        conn.close()

    def test_nothing_marked_done_shows_the_newest(self):
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], DONE_TS)
        self.assertEqual(row["preview"], "already done")

    def test_the_newest_marked_done_falls_back_to_the_open_one(self):
        archive(-9102)
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], OPEN_TS)
        self.assertEqual(row["preview"], "still open")

    def test_a_finished_chat_shows_its_whole_history_again(self):
        """Nothing open means no lens, so the drill-down opens on everything and
        the row is free to name the newest message once more."""
        archive(-9101, -9102)
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], DONE_TS)
        self.assertEqual(row["preview"], "already done")

    def test_a_muted_thread_never_dates_the_row(self):
        """The bug this shipped with. A muted thread is gone from the chat under
        every lens, so its messages cannot date or preview the row either, even
        when one of them is the newest open message in the chat."""
        mute(MUTED_TS, "muted and newest")
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], DONE_TS)
        self.assertEqual(row["preview"], "already done")

    def test_a_muted_thread_is_skipped_over_a_marked_done_one(self):
        """Both narrowings at once: The muted message is newest, the one below it
        is marked done, and the row must fall through to the open one."""
        mute(MUTED_TS, "muted and newest")
        archive(-9102)
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], OPEN_TS)
        self.assertEqual(row["preview"], "still open")

    def test_two_messages_in_one_second_pick_the_open_one(self):
        """The ceiling is `< anchor + 1`, so a REAL ts inside the anchor second
        is still a candidate and the archived filter is what rules it out."""
        conn = _conn()
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, text, "
            "is_meta, source) VALUES (-9103, ?, 'kp9103', 0, ?, 'same second', "
            "0, 'ios')", (CHAT, DONE_TS + 0.5))
        conn.commit()
        conn.close()
        archive(-9103)
        row = asyncio.run(_row())
        self.assertEqual(row["last_ts"], DONE_TS)
        self.assertEqual(row["preview"], "already done")

    def test_a_woken_chat_sorts_by_its_wake_time(self):
        """The list groups by `sort_ts`, so a chat back from a snooze is filed
        under its wake day. The row still dates itself off its message."""
        self.assertEqual(asyncio.run(_row())["sort_ts"], DONE_TS)
        woke = DONE_TS + 500
        conn = _conn()
        conn.execute("INSERT INTO message_triage (msg_id, snoozed_until) "
                     "VALUES (-9102, ?)", (woke,))
        conn.commit()
        conn.close()
        row = asyncio.run(_row())
        self.assertEqual((row["last_ts"], row["sort_ts"]), (DONE_TS, woke))


class MyOwnMessagesTest(unittest.TestCase):
    """My own message previews like anybody else's, credited to "You".

    The line skipped mine for two days (2026-09-19 to 2026-09-21). Writing the
    newest message in a chat then left the row quoting an older one from
    somebody else, which reads as a row that has not caught up."""

    def setUp(self):
        seed()

    def tearDown(self):
        conn = _conn()
        _wipe(conn)
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.commit()
        conn.close()

    def test_my_own_newest_message_is_the_preview(self):
        mine(-9120, DONE_TS + 600, "and here is my reply")
        row = asyncio.run(_row())
        self.assertEqual(row["preview"], "and here is my reply")
        self.assertTrue(row["preview_from_me"])

    def test_somebody_elses_message_is_not_credited_to_me(self):
        row = asyncio.run(_row())
        self.assertEqual(row["preview"], "already done")
        self.assertFalse(row["preview_from_me"])

    def test_my_own_message_still_obeys_the_lens(self):
        """Marked done is marked done, whoever wrote it. Mine is newest and
        marked done, so the row falls back to the open message under it."""
        mine(-9121, DONE_TS + 600, "my reply")
        archive(-9121, -9102)
        row = asyncio.run(_row())
        self.assertEqual(row["preview"], "still open")
        self.assertFalse(row["preview_from_me"])

    def test_a_chat_only_i_have_written_in_previews_my_message(self):
        """The case that had nothing left to show while mine were skipped."""
        conn = _conn()
        _wipe(conn)
        conn.commit()
        conn.close()
        mine(-9140, DONE_TS, "talking to myself")
        row = asyncio.run(_row())
        self.assertEqual(row["preview"], "talking to myself")
        self.assertTrue(row["preview_from_me"])

    def test_a_message_with_no_text_previews_as_media(self):
        """Null preview has one meaning again: The message carries no text."""
        conn = _conn()
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
            "is_media, is_meta, source) VALUES (-9150, ?, 'kp9150', 1, ?, 1, "
            "0, 'ios')", (CHAT, DONE_TS + 600))
        conn.commit()
        conn.close()
        row = asyncio.run(_row())
        self.assertIsNone(row["preview"])
        self.assertTrue(row["preview_from_me"])


if __name__ == "__main__":
    unittest.main()

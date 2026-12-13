#!/usr/bin/env python3
"""chat_stats must survive every write the app and the pipeline actually perform.

The dirty-set triggers are the only thing standing between a denormalized
counter and a chat list that lies. So this replays each kind of write against a
real schema and asserts, after each one, that chat_stats still equals a
from-scratch recompute. Anything that fails here is a wrong badge in production.

    uv run python -m unittest test_chat_stats
"""
from __future__ import annotations

import os
import sqlite3
import unittest

import chat_stats
import triage_sql

_UNMUTED = f"NOT {triage_sql.msg_thread_muted()}"

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT = "c@g.us"
OTHER = "d@g.us"


class ChatStatsSyncTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("INSERT INTO chats (chat_id) VALUES (?)", (CHAT,))
        self.db.commit()
        self._next_id = 1
        # A chat that starts with a normal mix: Incoming, outgoing, a system
        # event and an empty row (neither counts as visible).
        self.msg(text="hi", from_me=0)
        self.msg(text="there", from_me=0)
        self.msg(text="me too", from_me=1)
        self.msg(text="X joined", from_me=0, is_meta=1)
        self.msg(text="   ", from_me=0)
        self.settle()

    def tearDown(self):
        self.db.close()

    # ---------------------------------------------------------------- helpers --
    def msg(self, text=None, from_me=0, is_meta=0, is_media=0, chat=CHAT,
            ts=1000, msg_id=None):
        if msg_id is None:
            msg_id = self._next_id
            self._next_id += 1
        self.db.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
            "  is_meta, is_media, text, source) "
            "VALUES (?,?,?,?,?,?,?,?,'ios')",
            (msg_id, chat, f"k{msg_id}", from_me, ts, is_meta, is_media, text))
        self.db.commit()
        return msg_id

    def settle(self):
        chat_stats.refresh(self.db)

    def truth(self):
        """chat_stats as a full recompute would produce it."""
        return self.db.execute(f"""
            SELECT m.chat_id, COUNT(*), SUM(m.from_me = 0),
                   MAX(CAST(m.ts AS INTEGER)),
                   MAX(CASE WHEN {_UNMUTED} THEN CAST(m.ts AS INTEGER) END),
                   MAX(CASE WHEN {_UNMUTED} AND tr.archived_at IS NULL
                            THEN CAST(m.ts AS INTEGER) END),
                   SUM(tr.archived_at IS NULL),
                   SUM(m.from_me = 0 AND tr.archived_at IS NULL)
              FROM messages m
              LEFT JOIN message_triage tr ON tr.msg_id = m.msg_id
             WHERE m.is_visible = 1 GROUP BY m.chat_id
             ORDER BY m.chat_id""").fetchall()

    # Positional, because that is what stored() and truth() compare.
    _COLS = ("chat_id", "n_vis", "n_in", "last_ts", "feed_ts", "open_ts",
             "unarch_all", "unarch_in")

    def stored(self):
        return self.db.execute(
            f"SELECT {', '.join(self._COLS)} FROM chat_stats "
            "ORDER BY chat_id").fetchall()

    def stat(self, name, chat=CHAT):
        """One cached fact by name. Reading these by index silently re-pointed
        two assertions at the neighbouring column when open_ts landed mid-row."""
        by_chat = {r[0]: r for r in self.stored()}
        return by_chat[chat][self._COLS.index(name)]

    def assertSynced(self, msg=""):
        self.settle()
        self.assertEqual(self.truth(), self.stored(), msg)
        self.assertEqual([], self.db.execute(chat_stats.DRIFT).fetchall(),
                         "doctor's own invariant disagrees")

    def archive(self, chat=CHAT):
        """The exact upsert server.py's archive endpoint issues."""
        self.db.execute(
            "INSERT INTO message_triage (msg_id, archived_at) "
            "SELECT m.msg_id, 100 FROM messages m WHERE m.chat_id = ? "
            "ON CONFLICT(msg_id) DO UPDATE SET archived_at = excluded.archived_at "
            "  WHERE message_triage.archived_at IS NULL", (chat,))
        self.db.commit()

    # ------------------------------------------------------------------ tests --
    def test_baseline(self):
        self.assertSynced()
        self.assertEqual(self.stat("n_vis"), 3, "3 of 5 rows are visible")
        self.assertEqual(self.stat("n_in"), 2, "2 of those are incoming")

    def test_archive_a_chat(self):
        self.archive()
        self.assertSynced()
        self.assertEqual(self.stat("unarch_all"), 0, "nothing left unarchived")
        self.assertIsNone(self.stat("open_ts"), "and no open message to show")

    def test_new_message_reopens_an_archived_chat(self):
        self.archive()
        self.settle()
        self.msg(text="ping", from_me=0, ts=2000)
        self.assertSynced()
        self.assertEqual(self.stat("unarch_in"), 1, "the new one is open")
        self.assertEqual(self.stat("open_ts"), 2000, "and it is what the row shows")

    def test_unarchive_clears_via_update_then_delete(self):
        self.archive()
        self.settle()
        self.db.execute(
            "UPDATE message_triage SET archived_at = NULL WHERE msg_id IN "
            "(SELECT msg_id FROM messages WHERE chat_id = ?)", (CHAT,))
        self.db.execute("DELETE FROM message_triage "
                        "WHERE archived_at IS NULL AND snoozed_until IS NULL")
        self.db.commit()
        self.assertSynced()
        self.assertEqual(self.stat("unarch_all"), 3, "all three open again")

    def test_reclassification_flips_visibility(self):
        """classify.py (via migrate) rewrites is_meta over existing rows."""
        self.db.execute("UPDATE messages SET is_meta = 1 WHERE msg_id = 1")
        self.db.commit()
        self.assertSynced()
        self.assertEqual(self.stat("n_vis"), 2)

    def test_blanking_text_flips_visibility_through_trim(self):
        self.db.execute("UPDATE messages SET text = '   ' WHERE msg_id = 1")
        self.db.commit()
        self.assertSynced()
        self.assertEqual(self.stat("n_vis"), 2)

    def test_muting_a_thread_flags_its_chat(self):
        """thread_mutes is the one write that moves a cached fact (feed_ts,
        open_ts) without touching a message or a mark, so it carries its own
        trigger pair. Without them the chat row keeps dating itself off a thread
        the conversation no longer shows."""
        self.db.execute(
            "INSERT INTO threads (thread_id, chat_id, stable_key) "
            "VALUES (77, ?, 'sk77')", (CHAT,))
        self.db.execute(
            "UPDATE messages SET thread_id = 77 WHERE msg_id IN (1, 2, 3)")
        self.db.commit()
        self.settle()

        self.db.execute(
            "INSERT INTO thread_mutes (stable_key, muted_at) VALUES ('sk77', 1)")
        self.db.commit()
        self.assertSynced("muting must flag the chat")
        self.assertIsNone(self.stat("feed_ts"), "every message is muted now")
        self.assertIsNone(self.stat("open_ts"))

        self.db.execute("DELETE FROM thread_mutes WHERE stable_key = 'sk77'")
        self.db.commit()
        self.assertSynced("unmuting must flag it again")
        self.assertEqual(self.stat("feed_ts"), 1000)

    def test_first_message_in_a_brand_new_chat(self):
        # messages.chat_id REFERENCES chats, which is what keeps chat_stats' own
        # FK to chats satisfiable without any extra care.
        self.db.execute("INSERT INTO chats (chat_id) VALUES (?)", (OTHER,))
        self.db.commit()
        self.msg(text="hello", chat=OTHER)
        self.assertSynced()
        self.assertEqual(len(self.stored()), 2)

    def test_deleting_the_only_visible_message_prunes_the_row(self):
        self.db.execute("INSERT INTO chats (chat_id) VALUES (?)", (OTHER,))
        self.db.commit()
        mid = self.msg(text="hello", chat=OTHER)
        self.settle()
        self.assertEqual(len(self.stored()), 2)
        self.db.execute("DELETE FROM messages WHERE msg_id = ?", (mid,))
        self.db.commit()
        self.assertSynced()
        self.assertEqual(len(self.stored()), 1, "the empty chat's row is gone")

    def test_merge_lid_chats_rekeys_a_chat_id(self):
        """The janitor moves messages between chats. BOTH sides must settle."""
        self.db.execute("INSERT INTO chats (chat_id) VALUES (?)", (OTHER,))
        self.db.commit()
        self.db.execute("UPDATE messages SET chat_id = ? WHERE msg_id = 1",
                        (OTHER,))
        self.db.commit()
        self.assertSynced()
        stats = dict((r[0], r[1]) for r in self.stored())
        self.assertEqual(stats[CHAT], 2)
        self.assertEqual(stats[OTHER], 1)

    def test_triage_rows_cascade_on_message_delete(self):
        self.archive()
        self.settle()
        self.db.execute("DELETE FROM messages WHERE msg_id = 1")
        self.db.commit()
        self.assertSynced()

    def test_snooze_is_never_stored(self):
        """Snooze depends on now(), so it must stay out of chat_stats: The
        counters may not move when only a snooze changes."""
        before = self.stored()
        self.db.execute("INSERT INTO message_triage (msg_id, snoozed_until) "
                        "VALUES (1, 9999999999)")
        self.db.commit()
        self.assertSynced()
        self.assertEqual(before, self.stored())

    def test_rebuild_heals_drift_the_triggers_could_not_see(self):
        """The one real hole: A migration that rebuilds a table drops its
        triggers, and writes after that land unobserved. rebuild() is why that
        is survivable."""
        for t in ("chat_stats_msg_ai", "chat_stats_msg_au", "chat_stats_msg_ad"):
            self.db.execute(f"DROP TRIGGER {t}")
        self.db.commit()
        self.msg(text="unobserved", from_me=0, ts=3000)
        self.settle()
        self.assertNotEqual(self.truth(), self.stored(), "should be stale now")
        self.assertTrue(self.db.execute(chat_stats.DRIFT).fetchall(),
                        "doctor should be able to see this")
        chat_stats.rebuild(self.db)
        self.assertEqual(self.truth(), self.stored())
        self.assertEqual([], self.db.execute(chat_stats.DRIFT).fetchall())

    def test_a_write_between_recompute_and_clear_keeps_its_flag(self):
        """The 2026-08-06 wedge. One shared connection means two overlapping
        requests interleave statements INSIDE one transaction, so an archive can
        land after REFRESH has already read the old state. `DELETE FROM
        chat_stats_dirty` then dropped the flag un-acted-on and the chat stayed
        listed forever: Re-archiving it updates no row, fires no trigger, and so
        never flags it again."""
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute(chat_stats.REFRESH)
        self.db.execute(chat_stats.PRUNE)
        self.archive()                      # the interleaved write
        self.db.execute(chat_stats.CLEAR)
        self.db.commit()

        self.assertEqual(
            [(CHAT,)], self.db.execute("SELECT chat_id FROM chat_stats_dirty")
                              .fetchall(), "the flag must survive")
        self.settle()
        self.assertEqual(self.truth(), self.stored())
        self.assertEqual([], self.db.execute(chat_stats.DRIFT).fetchall())

    def test_a_settled_chat_does_not_keep_its_flag(self):
        # The other half: The check must not make every flag immortal.
        self.archive()
        self.settle()
        self.assertEqual(
            0, self.db.execute("SELECT COUNT(*) FROM chat_stats_dirty")
                      .fetchone()[0])

    def test_refresh_is_idempotent(self):
        self.settle()
        first = self.stored()
        self.settle()
        self.assertEqual(first, self.stored())
        self.assertEqual(
            0, self.db.execute(
                "SELECT COUNT(*) FROM chat_stats_dirty").fetchone()[0])


if __name__ == "__main__":
    unittest.main()

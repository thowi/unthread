#!/usr/bin/env python3
"""Tests for classify.py and the listable-thread predicate.

Both encode rules that are invisible at runtime when they go wrong: A
misclassified message simply isn't there, and a count that disagrees with its
list only shows up as a chat that drills straight back out. Stdlib unittest so
this runs with plain `python3 test_classify.py` too.

    uv run pytest test_classify.py
"""
from __future__ import annotations

import sqlite3
import time
import unittest

import classify
from classify import SOURCE_IOS, SOURCE_WA_WEB


def ios(mtype, *, media=False, body=False, mime=None, meta=False):
    m = {"message_type": mtype, "mime": mime, "meta": meta}
    return classify.classify(SOURCE_IOS, m, body, media)


class TestIosClassification(unittest.TestCase):
    def test_plain_text(self):
        c = ios(0, body=True)
        self.assertEqual((c.is_meta, c.is_media), (False, False))

    def test_system_event_without_text_is_meta(self):
        """The 2,723 rows the exporter's own `meta` flag missed: A group event it
        couldn't render into a sentence, which then threaded as conversation."""
        self.assertTrue(ios(6).is_meta)

    def test_system_event_with_text_is_still_meta(self):
        """And the ones it did render, as "The group name changed to <a JID>",
        which is wrong for an add/join. Text must not promote it to conversation."""
        self.assertTrue(ios(6, body=True).is_meta)

    def test_calls_and_revokes_are_meta(self):
        self.assertTrue(ios(10).is_meta)
        self.assertTrue(ios(14, body=True).is_meta)

    def test_media_with_bytes(self):
        c = ios(1, media=True, mime="image/jpeg")
        self.assertEqual((c.is_media, c.media_kind, c.media_missing),
                         (True, "image", False))

    def test_media_without_bytes_stays_a_message(self):
        """WhatsApp purges old attachments from the phone, so the backup
        describes photos it has no file for. They are still real messages."""
        c = ios(1)
        self.assertEqual((c.is_meta, c.is_media, c.media_kind, c.media_missing),
                         (False, True, "image", True))

    def test_ios_type_nouns_are_not_the_bridges(self):
        """iOS 2 is video and 3 is audio: The opposite of what the bridge's
        coarse ints mean, which is why message_type needs `source` to read."""
        self.assertEqual(ios(2).media_kind, "video")
        self.assertEqual(ios(3).media_kind, "audio")

    def test_unknown_type_with_text_is_conversation(self):
        """Business/template messages (25, 41, 42…) carry real text."""
        self.assertFalse(ios(41, body=True).is_meta)

    def test_unknown_type_with_nothing_is_meta(self):
        """Nothing to render and no attachment: A protocol event we have no name
        for. Marking it meta keeps the threader from building a ghost thread."""
        self.assertTrue(ios(59).is_meta)


class TestBridgeClassification(unittest.TestCase):
    def test_bridge_ints_are_not_read_as_ios_types(self):
        """Bridge 2 = ptt, and bridge 6 doesn't exist. Reading either as
        ZMESSAGETYPE would mark live audio as video and hide live messages."""
        c = classify.classify(SOURCE_WA_WEB, {"message_type": 2, "mime": None},
                              True, False)
        self.assertEqual((c.is_meta, c.is_media), (False, False))

    def test_bridge_media_is_pending_not_missing(self):
        """The bridge's bytes arrive by download or on the next backup, so its
        media is never 'missing' (a permanent state)."""
        c = classify.classify(SOURCE_WA_WEB, {"message_type": 1, "mime": "image/jpeg"},
                              False, True)
        self.assertEqual((c.is_media, c.media_missing), (True, False))

    def test_bridge_media_falls_back_to_its_own_ints(self):
        """The bridge often sends media with no mime. Its ints resolve those,
        read as its own vocabulary (2 = voice note), never as ZMESSAGETYPE."""
        c = classify.classify(SOURCE_WA_WEB, {"message_type": 2, "mime": None},
                              False, True)
        self.assertEqual(c.media_kind, "audio")

    def test_bridge_revoke_is_meta(self):
        c = classify.classify(SOURCE_WA_WEB, {"message_type": 0, "meta": True},
                              True, False)
        self.assertTrue(c.is_meta)

    def test_bridge_row_with_nothing_to_read_is_meta(self):
        """374 live rows on prod arrived with no attachment, no text and
        meta=false. Trusting that flag threaded them as conversation and left
        ghost threads behind: Nothing renderable is never a message."""
        c = classify.classify(SOURCE_WA_WEB, {"message_type": 0}, False, False)
        self.assertTrue(c.is_meta)


class TestReclassifyIsIdempotent(unittest.TestCase):
    def test_media_missing_survives_a_second_pass(self):
        """migrate.py reconstructs "did the source ship a file" from
        `is_media AND NOT media_missing`. If that were just `is_media`, a second
        migrate would read a missing photo as a present one and clear the flag."""
        first = ios(1)  # no file → media, missing
        has_file = first.is_media and not first.media_missing
        second = classify.classify(SOURCE_IOS, {"message_type": 1}, False, has_file)
        self.assertEqual(first, second)


class TriageFixture(unittest.TestCase):
    """A one-chat, one-thread DB with the columns the triage predicates touch."""

    def setUp(self):
        import server
        self.server = server
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE threads (thread_id INTEGER PRIMARY KEY, chat_id TEXT,
                                  stable_key TEXT, last_active_ts INTEGER);
            CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, thread_id INTEGER,
                                   chat_id TEXT, ts INTEGER, from_me INTEGER,
                                   is_meta INTEGER, is_media INTEGER,
                                   text TEXT, caption TEXT,
                                   -- Mirrors db/schema.sql: the listing
                                   -- predicates under test filter on it.
                                   is_visible INTEGER GENERATED ALWAYS AS (
                                     is_meta = 0 AND (is_media = 1
                                       OR COALESCE(NULLIF(TRIM(text), ''),
                                          NULLIF(TRIM(caption), '')) IS NOT NULL)
                                   ) VIRTUAL);
            CREATE TABLE message_triage (msg_id INTEGER PRIMARY KEY,
                                         archived_at INTEGER, snoozed_until INTEGER);
            -- Mute is keyed by thread, not by message, so _listed_sql joins it
            -- too. See db/schema.sql thread_mutes; test_mute_api.py covers the
            -- behaviour, this just has to exist for the predicates to compile.
            CREATE TABLE thread_mutes (stable_key TEXT PRIMARY KEY,
                                       muted_at INTEGER NOT NULL);
            CREATE TABLE chats (chat_id TEXT PRIMARY KEY, in_scope INTEGER);
            INSERT INTO chats VALUES ('c@g.us', 1);
            INSERT INTO threads VALUES (1, 'c@g.us', 'k1', 100);
            -- Its only message is a system event: nothing to render.
            INSERT INTO messages VALUES (1, 1, 'c@g.us', 100, 0, 1, 0, 'joined', NULL);
        """)

    def add_msg(self, msg_id: int, ts: int, from_me: int = 0, thread_id: int = 1):
        self.db.execute("INSERT INTO messages VALUES (?, ?, 'c@g.us', ?, ?, 0, 0,"
                        " 'hello', NULL)", (msg_id, thread_id, ts, from_me))

    def archive(self, *msg_ids: int, at: int = 1000):
        """What an archive gesture does: Mark every message it covers."""
        self.db.executemany("INSERT INTO message_triage (msg_id, archived_at) "
                            "VALUES (?, ?)", [(m, at) for m in msg_ids])

    def count(self, predicate: str) -> int:
        return self.db.execute(
            f"SELECT COUNT(*) FROM threads t WHERE {predicate}").fetchone()[0]


class TestListedPredicate(TriageFixture):
    """The count/list divergence, in SQL: A thread nobody hid, holding nothing
    renderable, must not be listed: The chat card counted it and the thread list
    then refused to return it."""

    def test_listed_excludes_the_ghost(self):
        self.assertEqual(self.count(self.server._listed_sql()), 0)

    def test_listed_keeps_a_real_thread(self):
        self.add_msg(2, 101)
        self.assertEqual(self.count(self.server._listed_sql()), 1)

    def test_listed_drops_threads_of_a_de_scoped_chat(self):
        """Threading eligibility can be revoked (an announce-only group, a
        re-derived speaker count) and scope.py deliberately keeps the threads it
        already built. The rows outlive the eligibility, so the predicate, not a
        delete: Is what stops them being listed."""
        self.add_msg(2, 101)
        self.assertEqual(self.count(self.server._listed_sql()), 1)
        self.db.execute("UPDATE chats SET in_scope = 0 WHERE chat_id = 'c@g.us'")
        self.assertEqual(self.count(self.server._listed_sql()), 0)
        # Non-destructive: The thread is still there, just not listed.
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 1)


class TestTriageSurvivesRethreading(TriageFixture):
    """The bug the per-message model exists to kill. Under the old thread-keyed
    watermark, re-threading un-archived things two ways: A thread absorbed later
    messages while keeping the marker that never covered them, and a re-cut minted
    a stable_key carrying no marker at all. Both are unrepresentable here: The
    predicates never read stable_key, so these tests assert on the operations
    that used to break it."""

    def test_archive_hides_the_thread(self):
        self.add_msg(2, 101)
        self.archive(1, 2)
        self.assertEqual(self.count(self.server._listed_sql()), 0)
        self.assertEqual(self.count(self.server._archived_sql()), 1)

    def test_a_new_message_resurfaces_it(self):
        self.add_msg(2, 101)
        self.archive(1, 2)
        self.add_msg(3, 102)
        self.assertEqual(self.count(self.server._listed_sql()), 1)

    def test_absorbing_older_messages_does_not_resurface_it(self):
        """merge_threads pulls another day-window's messages into this thread. They
        are OLDER than the archive but were never part of it, so they are unmarked
        and the thread is open: The user has not seen them. The watermark model
        got this backwards in both directions: It hid them (they predate the mark)
        while a merge of NEWER messages lapsed the archive entirely."""
        self.add_msg(2, 101)
        self.archive(1, 2)
        self.db.execute("INSERT INTO messages VALUES (9, NULL, 'c@g.us', 50, 0, 0, 0,"
                        " 'from another thread', NULL)")
        self.assertEqual(self.count(self.server._listed_sql()), 0)
        self.db.execute("UPDATE messages SET thread_id = 1 WHERE msg_id = 9")
        self.assertEqual(self.count(self.server._listed_sql()), 1)

    def test_rekeying_the_thread_changes_nothing(self):
        """A refine that mints a brand-new stable_key used to drop the archive on
        the floor."""
        self.add_msg(2, 101)
        self.archive(1, 2)
        self.db.execute("UPDATE threads SET stable_key = 'minted-anew'")
        self.assertEqual(self.count(self.server._listed_sql()), 0)

    def test_my_own_reply_does_not_resurface_it(self):
        self.add_msg(2, 101)
        self.archive(1, 2)
        self.add_msg(3, 102, from_me=1)
        self.assertEqual(self.count(self.server._listed_sql()), 0)

    def test_a_thread_only_i_speak_in_is_still_listed(self):
        """Own messages are activity when there is no one else: Otherwise a
        notes-to-self chat would never appear at all."""
        self.db.execute("DELETE FROM messages")
        self.add_msg(2, 101, from_me=1)
        self.assertEqual(self.count(self.server._listed_sql()), 1)
        self.archive(2)
        self.assertEqual(self.count(self.server._listed_sql()), 0)


class TestSnoozePredicate(TriageFixture):

    def snooze(self, *msg_ids: int, until: int):
        self.db.executemany("INSERT INTO message_triage (msg_id, snoozed_until) "
                            "VALUES (?, ?)", [(m, until) for m in msg_ids])

    def test_open_snooze_hides_and_reads_as_snoozed_not_archived(self):
        self.add_msg(2, 101)
        self.snooze(1, 2, until=int(time.time()) + 3600)
        self.assertEqual(self.count(self.server._listed_sql()), 0)
        self.assertEqual(self.count(self.server._thread_snoozed_sql()), 1)
        self.assertEqual(self.count(self.server._archived_sql()), 0)

    def test_a_lapsed_snooze_wakes_by_itself(self):
        """No sweeper: The mark simply stops matching."""
        self.add_msg(2, 101)
        self.snooze(1, 2, until=int(time.time()) - 1)
        self.assertEqual(self.count(self.server._listed_sql()), 1)
        self.assertEqual(self.count(self.server._thread_snoozed_sql()), 0)


class TestTickStatus(unittest.TestCase):
    """Outbound ✓✓ ticks. The rule that matters is what we DON'T claim: Receipts
    only exist for messages the bridge was live for, so anything older has to come
    back as unknown rather than as a message that was never delivered."""

    def status(self, **over):
        import server
        row = {"from_me": 1, "delivered_count": 0, "read_count": 0,
               "n_recipients": 1, "live_sent": 0}
        return server._tick_status({**row, **over})

    def test_incoming_never_has_ticks(self):
        self.assertIsNone(self.status(from_me=0, read_count=1))

    def test_no_receipts_and_not_live_captured_is_unknown(self):
        """The whole back catalogue. A single grey check here would assert these
        were never delivered, which we have no way of knowing."""
        self.assertIsNone(self.status())

    def test_live_send_with_no_receipt_yet_is_sent(self):
        self.assertEqual(self.status(live_sent=1), "sent")

    def test_delivered_then_read(self):
        self.assertEqual(self.status(delivered_count=1), "delivered")
        self.assertEqual(self.status(delivered_count=1, read_count=1), "read")

    def test_a_receipt_implies_the_message_is_receipt_era(self):
        """Even without live_sent: A receipt could only have arrived if we were
        connected, so the message is at least 'sent'."""
        self.assertEqual(self.status(delivered_count=0, read_count=0, live_sent=0),
                         None)
        self.assertEqual(self.status(n_recipients=3, delivered_count=1), "sent")

    def test_group_waits_for_everyone(self):
        """WhatsApp only upgrades the ticks once every recipient has acked.
        Partial delivery stays a single check."""
        self.assertEqual(self.status(n_recipients=3, delivered_count=2), "sent")
        self.assertEqual(self.status(n_recipients=3, delivered_count=3), "delivered")
        self.assertEqual(self.status(n_recipients=3, delivered_count=3, read_count=2),
                         "delivered")
        self.assertEqual(self.status(n_recipients=3, delivered_count=3, read_count=3),
                         "read")

    def test_unknown_group_size_falls_back_to_anyone(self):
        """n_recipients = 0 means we don't know the group's size (no member count
        captured). Guessing a threshold would be worse than saying 'someone read
        it', which is at least true."""
        self.assertEqual(self.status(n_recipients=0, read_count=1), "read")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""What is worth a browser notification (server.py `notifications`).

One rule: The chat is not muted in WhatsApp. The tests that matter are the ones
asserting SILENCE, and the ones pinning the three values `wa_muted_until` can
take (0, -1, and an expiry second) because getting -1 backwards would turn
"muted forever" into "muted until 1970" and notify on everything.

    uv run --with pytest pytest test_notifications.py
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

LOUD = "loud@g.us"        # not muted
FOREVER = "forever@g.us"  # muted with no end (wa_muted_until = -1)
LAPSED = "lapsed@g.us"    # timed mute that has already run out
TIMED = "timed@g.us"      # timed mute still running
DIRECT = "41791234567@s.whatsapp.net"   # not muted, and a 1:1
T0 = 1_700_000_000
LATER = int(time.time()) + 3600   # the filter compares against NOW, not T0


class NotifyTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("contacts", "reactions", "saved_messages", "message_triage",
                  "thread_mutes", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.executemany(
            "INSERT INTO chats (chat_id, name, chat_type, wa_muted_until) "
            "VALUES (?, ?, ?, ?)",
            [(LOUD, "Loud", "group", 0),
             (FOREVER, "Forever", "group", -1),
             (LAPSED, "Lapsed", "group", T0),
             (TIMED, "Timed", "group", LATER),
             (DIRECT, "Alex", "individual", 0)])
        conn.executemany(
            "INSERT INTO threads (thread_id, chat_id, stable_key, start_ts, end_ts, "
            "last_active_ts, n_msgs) VALUES (?, ?, ?, ?, ?, ?, 2)",
            [(1, LOUD, "kl", T0, T0, T0), (2, FOREVER, "kf", T0, T0, T0),
             (3, LAPSED, "kx", T0, T0, T0), (4, TIMED, "kt", T0, T0, T0)])
        self.conn = conn
        self.next_id = 100
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def msg(self, chat, offset, *, thread=None, from_me=0, text="hello"):
        self.next_id += 1
        mid = self.next_id
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, thread_id, stanza_id, sender, "
            "from_me, ts, text, is_meta, content_hash) "
            "VALUES (?, ?, ?, ?, 'Alice', ?, ?, ?, 0, ?)",
            (mid, chat, thread, f"S{mid}", from_me, T0 + offset, text, f"h{mid}"))
        self.conn.commit()
        return mid

    def chats_notified(self, since=T0):
        r = self.client.get("/api/notifications", params={"since": since})
        self.assertEqual(r.status_code, 200, r.text)
        return [it["chat_id"] for it in r.json()["items"]]

    def items(self, since=T0):
        r = self.client.get("/api/notifications", params={"since": since})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["items"]

    # --- the rule ----------------------------------------------------------

    def test_an_unmuted_chat_notifies(self):
        self.msg(LOUD, 10, thread=1)
        self.assertEqual(self.chats_notified(), [LOUD])

    def test_a_chat_muted_forever_stays_quiet(self):
        # The case this whole endpoint exists for, and the one -1 encodes.
        for i in range(10, 20):
            self.msg(FOREVER, i, thread=2)
        self.assertEqual(self.chats_notified(), [])

    def test_a_running_timed_mute_stays_quiet(self):
        self.msg(TIMED, 10, thread=4)
        self.assertEqual(self.chats_notified(), [])

    def test_a_lapsed_timed_mute_notifies_again(self):
        # Nothing runs to expire a mute. The comparison against now does it.
        self.msg(LAPSED, 10, thread=3)
        self.assertEqual(self.chats_notified(), [LAPSED])

    def test_a_chat_we_have_no_setting_for_notifies(self):
        # Silence has to be asked for: An unknown chat reads 0 and rings.
        self.msg(DIRECT, 10)
        self.assertEqual(self.chats_notified(), [DIRECT])

    def test_engagement_no_longer_matters(self):
        # A muted chat I write in myself is still muted. This is the deliberate
        # difference from the engagement filter that used to live here: Mute is a
        # statement, and it outranks any signal we could infer.
        self.msg(FOREVER, -20, thread=2, from_me=1, text="I said something")
        self.msg(FOREVER, 10, thread=2)
        self.assertEqual(self.chats_notified(), [])

    # --- and the silence ---------------------------------------------------

    def test_my_own_messages_are_not_news(self):
        self.msg(DIRECT, 10, from_me=1)
        self.assertEqual(self.chats_notified(), [])

    def test_nothing_older_than_since(self):
        self.msg(DIRECT, 10)
        self.assertEqual(self.chats_notified(since=T0 + 50), [])

    def test_done_is_done(self):
        mid = self.msg(DIRECT, 10)
        self.conn.execute(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 1)", (mid,))
        self.conn.commit()
        self.assertEqual(self.chats_notified(), [])

    def test_a_muted_thread_stays_muted(self):
        # Our OWN per-thread mute, unrelated to WhatsApp's chat-level one.
        self.msg(LOUD, 10, thread=1)
        self.conn.execute(
            "INSERT INTO thread_mutes (stable_key, muted_at) VALUES ('kl', 1)")
        self.conn.commit()
        self.assertEqual(self.chats_notified(), [])

    # --- reactions ---------------------------------------------------------

    def react(self, msg_id, *, from_me=0, actor="41799999999"):
        self.conn.execute(
            "INSERT INTO reactions (msg_id, actor, emoji, ts, from_me) "
            "VALUES (?, ?, '👍', ?, ?)", (msg_id, actor, T0 + 20, from_me))
        self.conn.commit()

    def contact(self, jid_key, name):
        self.conn.execute(
            "INSERT INTO contacts (jid_key, name) VALUES (?, ?)", (jid_key, name))
        self.conn.commit()

    def reactions_notified(self):
        return [it for it in self.items() if it["kind"] == "reaction"]

    def test_someone_reacting_to_mine(self):
        self.react(self.msg(DIRECT, 10, from_me=1))
        [it] = self.reactions_notified()
        self.assertEqual(it["emoji"], "👍")

    def test_not_a_reaction_between_other_people(self):
        # Someone reacting to someone else's message is their conversation. The
        # message they reacted to is still news on its own, hence the filter.
        self.react(self.msg(DIRECT, 10))
        self.assertEqual(self.reactions_notified(), [])

    def test_not_my_own_reaction(self):
        self.react(self.msg(DIRECT, 10, from_me=1), from_me=1)
        self.assertEqual(self.reactions_notified(), [])

    # --- what the notification says ----------------------------------------

    def test_a_group_names_the_sender_and_a_one_to_one_does_not(self):
        self.msg(LOUD, 10, thread=1, text="in the group")
        self.msg(DIRECT, 11, text="just us")
        group, direct = self.items()
        self.assertEqual(group["sender"], "Alice")
        # In a 1:1 the chat title already IS the sender. Repeating it stutters.
        self.assertIsNone(direct["sender"])
        self.assertEqual(direct["body"], "just us")

    # Who reacted (app feedback #7). `sender` carries them, on the same rule the
    # message half uses, so one notification format serves both kinds.

    def test_a_group_reaction_names_who_reacted(self):
        # WhatsApp addresses a live reactor by LID. contacts.jid_key holds the
        # bare digits, which is the only reason this resolves at all.
        self.contact("122200000004182", "Felix")
        self.react(self.msg(LOUD, 10, thread=1, from_me=1),
                   actor="122200000004182@lid")
        [it] = self.reactions_notified()
        self.assertEqual(it["sender"], "Felix")

    def test_a_one_to_one_reaction_does_not_repeat_the_chat_name(self):
        self.contact("41791234567", "Alex")
        self.react(self.msg(DIRECT, 10, from_me=1), actor="41791234567@lid")
        [it] = self.reactions_notified()
        self.assertIsNone(it["sender"])

    def test_a_reaction_from_a_phone_backup_names_nobody(self):
        # The backup path stores the reaction's own key id, not a JID. Nothing
        # can name that person, so the notification reads as it always did.
        self.react(self.msg(LOUD, 10, thread=1, from_me=1), actor="3A7F1C9E")
        [it] = self.reactions_notified()
        self.assertIsNone(it["sender"])


if __name__ == "__main__":
    unittest.main()

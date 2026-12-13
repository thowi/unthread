#!/usr/bin/env python3
"""Composing an @-mention (feedback #2).

A mention is two strings that must agree: The bare id stays in the message text,
which is what a WhatsApp client renders as a name, and the full JID rides beside
it in ContextInfo.MentionedJID, which is what actually pings the person. The app
only ever handles the first, so `server._mention_jids` produces the second at
enqueue time, off the archive: It is the only thing that knows whether an id is a
LID or a phone number.

    uv run --with pytest pytest test_send_mentions.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

GROUP = "mention@g.us"
DIRECT = "41791111111@s.whatsapp.net"   # a 1:1 chat, and the only place Dana is
                                        # (labelled 'ios', as the exporter labels them)
ALEX = "244500000006876"                # a group member, addressed by LID
SAM = "41792222222"                     # a group member, addressed by phone
DANA = "41791111111"                    # speaks only in the 1:1 above


class MentionResolveTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("wa_send_queue", "messages", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.executemany(
            "INSERT INTO chats (chat_id, name, chat_type) VALUES (?, ?, ?)",
            [(GROUP, "Trip", "group"), (DIRECT, "Dana", "ios")])
        conn.executemany(
            "INSERT INTO messages (msg_id, chat_id, sender, sender_jid, from_me, "
            "ts, text, is_meta, is_media, content_hash) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, 0, 0, ?)",
            [
                (1, GROUP, "Alex", f"{ALEX}@lid", 1000, "hi", "h1"),
                (2, GROUP, "Sam", f"{SAM}@s.whatsapp.net", 1001, "yo", "h2"),
                (3, DIRECT, "Dana", f"{DANA}@s.whatsapp.net", 1002, "hey", "h3"),
            ])
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def send(self, text: str, action_id: str = "a1", chat: str = GROUP):
        r = self.client.post(
            f"/api/chats/{chat}/send",
            json={"action_id": action_id, "kind": "text", "text": text})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def queued(self, action_id: str = "a1"):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        row = conn.execute(
            "SELECT mentions FROM wa_send_queue WHERE action_id = ?",
            (action_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def test_a_group_member_resolves_to_their_lid(self):
        # The suffix is the whole point: WhatsApp re-addresses people by LID, and
        # a phone JID for someone it knows as a LID pings nobody.
        self.send(f"@{ALEX} can you look?")
        self.assertEqual(self.queued(), [f"{ALEX}@lid"])

    def test_several_mentions_keep_the_order_they_were_typed(self):
        self.send(f"@{SAM} and @{ALEX}")
        self.assertEqual(self.queued(),
                         [f"{SAM}@s.whatsapp.net", f"{ALEX}@lid"])

    def test_the_same_person_twice_is_listed_once(self):
        self.send(f"@{ALEX} @{ALEX}")
        self.assertEqual(self.queued(), [f"{ALEX}@lid"])

    def test_someone_who_only_ever_wrote_privately_still_resolves(self):
        # The 1:1 chats are the second source, which is how a contact who has
        # never spoken in this group is placed at all.
        self.send(f"@{DANA} joining?")
        self.assertEqual(self.queued(), [f"{DANA}@s.whatsapp.net"])

    def test_an_unplaceable_id_is_left_out(self):
        # The message still goes, with the digits showing. That is exactly what
        # it did before mentions existed, so it is the right way to fail.
        self.send("@999888777666 who?")
        self.assertIsNone(self.queued())

    def test_a_message_with_no_mentions_stores_nothing(self):
        self.send("no mentions here")
        self.assertIsNone(self.queued())

    def test_an_email_address_is_not_a_mention(self):
        # An `@` only opens a mention at the start of a word, matching the
        # composer's own rule (web/src/lib/mentions.ts).
        self.send(f"write to sam@{SAM}.example")
        self.assertIsNone(self.queued())


class RepeatedActionTest(unittest.TestCase):
    """A retry reuses its action_id, and its first try may still be in flight."""

    def setUp(self):
        MentionResolveTest.setUp(self)

    def test_a_retry_that_races_its_first_try_returns_the_first(self):
        # The first try lands while the retry resolves its mentions, so the
        # retry passes the idempotency check and meets the row at the INSERT.
        resolve = server._mention_jids

        async def first_try_lands(db, chat_id, body):
            with sqlite3.connect(DB) as conn:
                conn.execute(
                    "INSERT INTO wa_send_queue (action_id, chat_id, kind, body) "
                    "VALUES ('a1', ?, 'text', 'first try')", (GROUP,))
            conn.close()
            return await resolve(db, chat_id, body)

        with mock.patch.object(server, "_mention_jids", first_try_lands):
            r = self.client.post(
                f"/api/chats/{GROUP}/send",
                json={"action_id": "a1", "kind": "text", "text": "retry"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["body"], r.json()["status"]),
                         ("first try", "pending"))
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM wa_send_queue").fetchone()[0], 1)


class ChatPeopleTest(unittest.TestCase):
    """Who the composer's @-picker can offer."""

    def setUp(self):
        MentionResolveTest.setUp(self)

    def people(self, chat: str = GROUP):
        r = self.client.get(f"/api/chats/{chat}/people")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_everyone_who_has_spoken_most_recent_first(self):
        self.assertEqual(
            self.people(),
            [{"id": SAM, "name": "Sam"}, {"id": ALEX, "name": "Alex"}])

    def test_a_person_with_an_old_phone_id_is_offered_once_by_lid(self):
        # Alex wrote by phone before WhatsApp re-addressed the group by LID. The
        # archive cannot link the two ids, but the same name in the same chat
        # is the same person, and only the LID still pings them.
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, sender, sender_jid, from_me, "
            "ts, text, is_meta, is_media, content_hash) "
            "VALUES (4, ?, 'Alex', '41793333333@s.whatsapp.net', 0, 2000, 'x', "
            "0, 0, 'h4')", (GROUP,))
        conn.commit()
        self.assertEqual(
            self.people(),
            [{"id": SAM, "name": "Sam"}, {"id": ALEX, "name": "Alex"}])

    def test_a_chat_nobody_has_spoken_in_is_empty(self):
        self.assertEqual(self.people("nobody@g.us"), [])

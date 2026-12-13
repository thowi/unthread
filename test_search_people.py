#!/usr/bin/env python3
"""Groups in common (`GET /api/search/people`, server.py).

The third kind of match in the list pane: Not a chat the query NAMES and not a
message the query APPEARS IN, but a group someone of that name posts in. Nothing
else in the app can answer "which groups am I in with Nina?", so these tests pin
what "in common" is allowed to mean: The roster isn't stored, so the answer is
built from who has spoken, and every way of speaking that isn't a conversation
has to stay out of it.

    uv run --with pytest pytest test_search_people.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy


def reset_db():
    conn = sqlite3.connect(DB)
    for t in ("message_triage", "messages", "threads", "chats", "contacts"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    return conn


def add_chat(conn, chat_id, name):
    conn.execute(
        "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, ?, 0)", (chat_id, name))
    conn.commit()


def add_contact(conn, jid_key, name, source="addressbook"):
    conn.execute(
        "INSERT INTO contacts (jid_key, name, source) VALUES (?, ?, ?)",
        (jid_key, name, source))
    conn.commit()


def add_msg(conn, msg_id, chat_id, ts, text, sender=None, from_me=0, is_meta=0,
            sender_jid=None):
    conn.execute(
        "INSERT INTO messages (msg_id, chat_id, from_me, sender, sender_jid, ts, "
        "text, is_meta, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (msg_id, chat_id, from_me, sender, sender_jid, ts, text, is_meta,
         f"h{msg_id}"))
    conn.commit()


class SearchPeopleTest(unittest.TestCase):
    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def groups(self, q):
        r = self.client.get("/api/search/people", params={"q": q})
        self.assertEqual(r.status_code, 200)
        return r.json()["groups"]


class TestWhatCounts(SearchPeopleTest):
    def test_a_group_they_post_in_is_in_common(self):
        add_chat(self.conn, "a@g.us", "Alpha")
        add_chat(self.conn, "b@g.us", "Beta")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="Nina Sample")
        add_msg(self.conn, 2, "b@g.us", 200, "hi", sender="Toby Testuser")

        g = self.groups("nina")
        self.assertEqual([x["chat_id"] for x in g], ["a@g.us"])
        self.assertEqual(g[0]["people"], "Nina Sample")

    def test_newest_first_and_the_row_lands_on_their_newest_message(self):
        add_chat(self.conn, "a@g.us", "Alpha")
        add_chat(self.conn, "b@g.us", "Beta")
        add_msg(self.conn, 1, "a@g.us", 100, "old", sender="Nina Sample")
        add_msg(self.conn, 2, "a@g.us", 500, "new", sender="Nina Sample")
        add_msg(self.conn, 3, "a@g.us", 900, "not hers", sender="Toby Testuser")
        add_msg(self.conn, 4, "b@g.us", 700, "hi", sender="Nina Sample")

        g = self.groups("nina")
        self.assertEqual([x["chat_id"] for x in g], ["b@g.us", "a@g.us"])
        alpha = g[1]
        self.assertEqual((alpha["msg_id"], alpha["ts"], alpha["n"]), (2, 500, 2))

    def test_a_bare_id_sender_resolves_through_contacts(self):
        """Backup rows carry a display name in `sender`. Live bridge rows carry a
        bare id. Matching the column alone would find one source and not the
        other, which is the whole archive for half the chats."""
        add_chat(self.conn, "a@g.us", "Alpha")
        add_contact(self.conn, "41791234567", "Nina Sample")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="41791234567")

        self.assertEqual([x["chat_id"] for x in self.groups("nina")], ["a@g.us"])

    def test_a_lid_addressed_sender_resolves_too(self):
        """The other contact join: The author's full JID, keyed on its bare part.
        WhatsApp re-addresses people by LID, so this is the form live rows arrive
        in for a growing share of the corpus."""
        add_chat(self.conn, "a@g.us", "Alpha")
        add_contact(self.conn, "157300000003622", "Nina Sample")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="whoever",
                sender_jid="157300000003622@lid")

        self.assertEqual([x["chat_id"] for x in self.groups("nina")], ["a@g.us"])

    def test_two_matching_people_are_one_row_naming_both(self):
        add_chat(self.conn, "a@g.us", "Alpha")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="Nina Sample")
        add_msg(self.conn, 2, "a@g.us", 200, "hi", sender="Nina Testcase")

        [g] = self.groups("nina")
        self.assertEqual(sorted(g["people"].split(",")), ["Nina Sample", "Nina Testcase"])
        self.assertEqual(g["n"], 2)


class TestWhatDoesNot(SearchPeopleTest):
    def test_the_one_to_one_with_them_is_not_a_group_in_common(self):
        """It is already the first section's answer: Listing it again under a
        heading that means "and where else" is noise."""
        add_chat(self.conn, "41791234567@s.whatsapp.net", "Nina Sample")
        add_msg(self.conn, 1, "41791234567@s.whatsapp.net", 100, "hi",
                sender="Nina Sample")

        self.assertEqual(self.groups("nina"), [])

    def test_a_system_event_naming_them_is_not_a_conversation(self):
        """"Nina left the group" would otherwise make every group they ever
        passed through look like one you talk in."""
        add_chat(self.conn, "a@g.us", "Alpha")
        add_msg(self.conn, 1, "a@g.us", 100, "left", sender="Nina Sample",
                is_meta=1)

        self.assertEqual(self.groups("nina"), [])

    def test_my_own_messages_do_not_put_a_group_in_common_with_me(self):
        add_chat(self.conn, "a@g.us", "Nina fan club")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="Nina Sample",
                from_me=1)

        self.assertEqual(self.groups("nina"), [])

    def test_a_wildcard_in_the_query_is_a_character_not_a_pattern(self):
        """LIKE's own metacharacters reach this from a text box, so `%` has to
        match a literal percent sign rather than every person in the archive."""
        add_chat(self.conn, "a@g.us", "Alpha")
        add_msg(self.conn, 1, "a@g.us", 100, "hi", sender="Nina Sample")

        self.assertEqual(self.groups("%"), [])
        self.assertEqual(self.groups("_ina"), [])


if __name__ == "__main__":
    unittest.main()

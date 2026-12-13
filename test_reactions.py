#!/usr/bin/env python3
"""Emoji reactions: The live upsert (api/ingest.py) and what the message API
says about them.

WhatsApp gives each person ONE reaction per message, so changing it and taking
it off are the same operation arriving as the same (message, actor) key. Getting
that wrong is invisible in the tally and only shows up as a pill that never
changes.

    uv run --with pytest pytest test_reactions.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server
import api.ingest as ingest

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "react@g.us"
STANZA = "3EB0AAAABBBBCCCC"
MSG = 1
THEM = "41791234567@s.whatsapp.net"
TOKEN = "test-wa-web-token"


class ReactionIngestTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("reactions", "messages", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute(
            "INSERT INTO chats (chat_id, name) VALUES (?, 'React')", (CHAT,))
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, "
            "ts, text, is_meta, content_hash) "
            "VALUES (?, ?, ?, 'Alice', 0, 1000, 'hi', 0, 'h1')",
            (MSG, CHAT, STANZA))
        conn.commit()
        # The push path has its own token. The suite never sets one.
        self.addCleanup(setattr, ingest, "UNTHREAD_INGEST_TOKEN",
                        ingest.UNTHREAD_INGEST_TOKEN)
        ingest.UNTHREAD_INGEST_TOKEN = TOKEN
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def push(self, emoji: str, *, actor: str = THEM, from_me: bool = False):
        r = self.client.post(
            "/api/ingest/wa-web/reactions",
            headers={"authorization": f"Bearer {TOKEN}"},
            json={"reactions": [{
                "chat_id": CHAT, "target_stanza_id": STANZA, "actor": actor,
                "emoji": emoji, "from_me": from_me, "ts": 1001,
            }]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def pills(self):
        """The tally alone. Who reacted is asserted on its own below, so the
        tests about counting stay about counting."""
        return [{k: v for k, v in p.items() if k != "actors"}
                for p in self.reactions()]

    def actors(self):
        """Who is behind every pill, sorted: json_group_array follows the scan,
        which is not an order the API promises."""
        return sorted((a for p in self.reactions() for a in p["actors"]),
                      key=lambda a: (a["id"] or "", a["me"]))

    def reactions(self):
        r = self.client.get(f"/api/chats/{CHAT}/messages")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["messages"][0]["reactions"]

    def test_a_reaction_lands(self):
        self.assertEqual(self.push("👍"), {"applied": 1, "unmatched": 0})
        self.assertEqual(self.pills(),
                         [{"emoji": "👍", "count": 1, "mine": False}])

    def test_changing_it_replaces_the_pill(self):
        # One reaction per person: ❤️ REPLACES 👍, it doesn't join it. The upsert
        # used to keep the old emoji and update only from_me.
        self.push("👍")
        self.push("❤️")
        self.assertEqual(self.pills(),
                         [{"emoji": "❤️", "count": 1, "mine": False}])

    def test_an_empty_emoji_takes_it_off(self):
        self.push("👍")
        self.push("")
        self.assertEqual(self.pills(), [])

    def test_mine_survives_a_change(self):
        self.push("👍", from_me=True)
        self.push("😂", from_me=True)
        self.assertEqual(self.pills(),
                         [{"emoji": "😂", "count": 1, "mine": True}])

    def test_two_people_two_pills(self):
        self.push("👍", actor=THEM)
        self.push("👍", actor="41792345678@s.whatsapp.net", from_me=True)
        self.assertEqual(self.pills(),
                         [{"emoji": "👍", "count": 2, "mine": True}])

    def test_a_pill_names_who_reacted(self):
        # The sheet behind a pill lists people, so the tally has to carry them
        # (feedback #5). Bare ids, resolved to names in the browser.
        self.push("👍", actor=THEM)
        self.push("👍", actor="41792345678@s.whatsapp.net", from_me=True)
        self.assertEqual(self.actors(), [
            {"id": "41791234567", "me": False},
            {"id": "41792345678", "me": True},
        ])

    def test_a_backup_reaction_names_nobody(self):
        # The backup road stores the reaction's own key id where the reactor
        # belongs (repair_stanza_ids.import_reactions). Anything without an `@`
        # is therefore not a person, and must not be offered as one.
        self.push("👍", actor="anon:👍")
        self.assertEqual(self.actors(), [{"id": None, "me": False}])

    def test_an_unknown_target_is_skipped_not_fatal(self):
        r = self.client.post(
            "/api/ingest/wa-web/reactions",
            headers={"authorization": f"Bearer {TOKEN}"},
            json={"reactions": [{
                "chat_id": CHAT, "target_stanza_id": "nope", "actor": THEM,
                "emoji": "👍",
            }]})
        self.assertEqual(r.json(), {"applied": 0, "unmatched": 1})


if __name__ == "__main__":
    unittest.main()

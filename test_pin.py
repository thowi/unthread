#!/usr/bin/env python3
"""Pinned chats: WhatsApp's own pin, and a pin made here on its way there.

The pin made here is a WISH (db/schema.sql chats.pin_wish) until the bridge
confirms it on WhatsApp. These tests pin the three rules that keep the two
sides from disagreeing for good:

  * the wish wins while it is pending, so the list obeys you at once,
  * the bridge's ok settles exactly the wish it was handed, never a newer one,
  * a wish that runs out of attempts is dropped, so WhatsApp's answer wins.

    uv run --with pytest pytest test_pin.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server
import api.ingest as ingest

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

OLD = "old@s.whatsapp.net"            # quiet for longer, so it sorts last unpinned
NEW = "new@s.whatsapp.net"
TOKEN = "test-wa-web-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}


class PinTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        for t in ("wa_state_sync", "message_triage", "messages", "threads",
                  "chats"):
            self.conn.execute(f"DELETE FROM {t}")
        for i, (chat, ts) in enumerate(((OLD, 1000), (NEW, 2000)), start=1):
            self.conn.execute(
                "INSERT INTO chats (chat_id, name, chat_type, in_scope) "
                "VALUES (?, ?, 'individual', 0)",
                (chat, chat))
            self.conn.execute(
                "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
                "content_hash) VALUES (?, ?, 0, ?, 'hi', 0, ?)", (i, chat, ts, f"h{i}"))
        self.conn.commit()
        # The bridge's endpoints have their own token. The suite never sets one.
        self.addCleanup(setattr, ingest, "UNTHREAD_INGEST_TOKEN",
                        ingest.UNTHREAD_INGEST_TOKEN)
        ingest.UNTHREAD_INGEST_TOKEN = TOKEN
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def order(self):
        r = self.client.get("/api/chats")
        self.assertEqual(r.status_code, 200, r.text)
        return [(c["chat_id"], c["pinned"]) for c in r.json()["chats"]]

    def pending(self):
        r = self.client.get("/api/ingest/wa-web/state/pending", headers=AUTH)
        self.assertEqual(r.status_code, 200, r.text)
        return [a for a in r.json()["actions"] if a["action"] in ("pin", "unpin")]

    def ack(self, a, result):
        r = self.client.post("/api/ingest/wa-web/state/ack", headers=AUTH,
                             json={"acks": [{**a, "result": result}]})
        self.assertEqual(r.status_code, 200, r.text)

    def chat(self, chat_id):
        return self.conn.execute(
            "SELECT wa_pinned, pin_wish, pin_wish_attempts FROM chats "
            "WHERE chat_id = ?", (chat_id,)).fetchone()

    def test_unpinned_list_is_by_recency(self):
        self.assertEqual(self.order(), [(NEW, False), (OLD, False)])

    def test_whatsapps_pin_tops_the_list(self):
        self.conn.execute("UPDATE chats SET wa_pinned = 1 WHERE chat_id = ?", (OLD,))
        self.conn.commit()
        self.assertEqual(self.order(), [(OLD, True), (NEW, False)])

    def test_a_pin_here_shows_at_once_and_queues_for_whatsapp(self):
        self.assertEqual(self.client.post(f"/api/chats/{OLD}/pin").status_code, 200)
        self.assertEqual(self.order(), [(OLD, True), (NEW, False)])
        [a] = self.pending()
        self.assertEqual((a["chat_id"], a["action"]), (OLD, "pin"))
        r = self.client.get(f"/api/chats/{OLD}/messages")
        self.assertTrue(r.json()["pinned"])

    def test_ok_makes_it_whatsapps_state(self):
        self.client.post(f"/api/chats/{OLD}/pin")
        [a] = self.pending()
        self.ack(a, "ok")
        self.assertEqual(self.chat(OLD), (1, None, 0))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.order()[0], (OLD, True))

    def test_unpin_here_beats_whatsapps_pin_until_confirmed(self):
        self.conn.execute("UPDATE chats SET wa_pinned = 1 WHERE chat_id = ?", (OLD,))
        self.conn.commit()
        self.client.delete(f"/api/chats/{OLD}/pin")
        self.assertEqual(self.order(), [(NEW, False), (OLD, False)])
        [a] = self.pending()
        self.assertEqual(a["action"], "unpin")
        self.ack(a, "ok")
        self.assertEqual(self.chat(OLD), (0, None, 0))

    def test_an_ok_for_an_older_wish_leaves_the_newer_one_pending(self):
        self.client.post(f"/api/chats/{OLD}/pin")
        [a] = self.pending()
        # You unpin again before the bridge's ok for the pin lands.
        self.conn.execute(
            "UPDATE chats SET pin_wish = 0, pin_wish_at = pin_wish_at + 1 "
            "WHERE chat_id = ?", (OLD,))
        self.conn.commit()
        self.ack(a, "ok")
        self.assertEqual(self.chat(OLD), (0, 0, 0))
        [b] = self.pending()
        self.assertEqual(b["action"], "unpin")

    def test_a_wish_that_keeps_failing_is_dropped(self):
        self.client.post(f"/api/chats/{OLD}/pin")
        [a] = self.pending()
        for _ in range(ingest.WA_STATE_MAX_ATTEMPTS - 1):
            self.ack(a, "error")
            self.assertEqual(len(self.pending()), 1)
        self.ack(a, "error")
        self.assertEqual(self.chat(OLD), (0, None, 0))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.order()[1], (OLD, False))

    def test_unknown_chat_is_a_404(self):
        self.assertEqual(
            self.client.post("/api/chats/nope@g.us/pin").status_code, 404)


if __name__ == "__main__":
    unittest.main()

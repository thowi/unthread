#!/usr/bin/env python3
"""Scheduled sends: A queued message held back until its time.

The queue row is the whole feature. server.enqueue_send stores `send_at`, the
bridge poll (api/ingest send/pending) only hands a row out once it is due, and
for 3 minutes after. Past that it is held until the user sends or cancels it. These tests move a row's time instead of the clock.

    uv run --with pytest pytest test_send_schedule.py
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

from fastapi.testclient import TestClient

import server
from api import ingest

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "later@g.us"
TOKEN = "test-bridge-token"
TARGET = 1        # a message to reply to


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        for t in ("wa_send_queue", "messages", "chats"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Later', 0)",
            (CHAT,))
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, "
            "ts, text, is_media, is_meta, content_hash) "
            "VALUES (?, ?, '3EB0T', 'Alice', 0, ?, 'dinner?', 0, 0, 'h1')",
            (TARGET, CHAT, int(time.time()) - 60))
        self.conn.commit()
        self.addCleanup(setattr, ingest, "UNTHREAD_INGEST_TOKEN",
                        ingest.UNTHREAD_INGEST_TOKEN)
        ingest.UNTHREAD_INGEST_TOKEN = TOKEN
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def schedule(self, action_id="s1", in_s=3600, kind="text", text="morning!",
                 target=None):
        body = {"action_id": action_id, "kind": kind, "text": text,
                "send_at": int(time.time()) + in_s}
        if target is not None:
            body["target_msg_id"] = target
        return self.client.post(f"/api/chats/{CHAT}/send", json=body)

    def move(self, action_id, by_s):
        """Shift a row's time relative to now: Negative is in the past."""
        self.conn.execute("UPDATE wa_send_queue SET send_at = ? WHERE action_id = ?",
                          (int(time.time()) + by_s, action_id))
        self.conn.commit()

    def pending(self):
        r = self.client.get("/api/ingest/wa-web/send/pending",
                            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        return [a["action_id"] for a in r.json()["actions"]]

    def listed(self):
        r = self.client.get(f"/api/chats/{CHAT}/scheduled")
        self.assertEqual(r.status_code, 200)
        return [(s["action_id"], s["state"]) for s in r.json()["sends"]]

    def cancel(self, action_id):
        return self.client.delete(f"/api/chats/{CHAT}/scheduled/{action_id}")

    def test_held_back_until_due(self):
        r = self.schedule()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNotNone(r.json()["send_at"])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.listed(), [("s1", "scheduled")])
        self.move("s1", -5)
        self.assertEqual(self.pending(), ["s1"])
        self.assertEqual(self.listed(), [("s1", "sending")])

    def test_a_reply_can_be_scheduled(self):
        r = self.schedule(kind="reply", target=TARGET)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kind"], "reply")
        self.assertEqual(self.listed(), [("s1", "scheduled")])

    def test_missed_after_three_minutes(self):
        self.schedule()
        self.move("s1", -ingest.SEND_STALE_AFTER_S - 60)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.listed(), [("s1", "missed")])
        # Clearing a missed one is a cancel, and it leaves the list.
        self.assertEqual(self.cancel("s1").status_code, 200)
        self.assertEqual(self.listed(), [])

    def test_cancelled_never_goes_out(self):
        self.schedule()
        self.assertEqual(self.cancel("s1").status_code, 200)
        self.move("s1", -5)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.listed(), [])

    def test_too_late_to_cancel_once_due(self):
        self.schedule()
        self.move("s1", 10)       # inside the cancel margin
        self.assertEqual(self.cancel("s1").status_code, 409)
        self.assertEqual(self.listed(), [("s1", "sending")])

    def test_cancel_unknown_is_404(self):
        self.assertEqual(self.cancel("nope").status_code, 404)
        # A plain send is not a scheduled one.
        self.client.post(f"/api/chats/{CHAT}/send",
                         json={"action_id": "now", "kind": "text", "text": "hi"})
        self.assertEqual(self.cancel("now").status_code, 404)

    def test_due_order_beats_queue_order(self):
        self.schedule("early")
        self.move("early", -30)
        self.client.post(f"/api/chats/{CHAT}/send",
                         json={"action_id": "now", "kind": "text", "text": "hi"})
        self.assertEqual(self.pending(), ["early", "now"])

    def test_only_messages_and_only_ahead(self):
        self.assertEqual(self.schedule(kind="react", text="👍",
                                       target=TARGET).status_code, 422)
        self.assertEqual(self.schedule(in_s=10).status_code, 422)
        self.assertEqual(self.schedule(in_s=400 * 86400).status_code, 422)
        self.assertEqual(self.listed(), [])

    def send_now(self, action_id="p1"):
        """A plain send, queued long enough ago to be held."""
        self.client.post(f"/api/chats/{CHAT}/send", json={
            "action_id": action_id, "kind": "text", "text": "late"})
        self.conn.execute("UPDATE wa_send_queue SET created_at = ? WHERE action_id = ?",
                          (int(time.time()) - ingest.SEND_STALE_AFTER_S - 60, action_id))
        self.conn.commit()

    def held(self):
        r = self.client.get("/api/sends/held")
        self.assertEqual(r.status_code, 200)
        return [(s["action_id"], s["chat_name"]) for s in r.json()["sends"]]

    def test_a_stale_send_waits_for_a_choice(self):
        self.send_now()
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.held(), [("p1", "Later")])
        self.assertEqual(self.client.post("/api/sends/held/p1/send").status_code, 200)
        self.assertEqual(self.held(), [])
        self.assertEqual(self.pending(), ["p1"])
        self.assertEqual(self.listed(), [])     # still not a scheduled one

    def test_a_held_send_can_be_cancelled(self):
        self.send_now()
        self.assertEqual(self.client.delete("/api/sends/held/p1").status_code, 200)
        self.assertEqual((self.held(), self.pending()), ([], []))
        self.assertEqual(self.client.delete("/api/sends/held/p1").status_code, 404)

    def test_status_tells_a_sent_message_from_a_waiting_one(self):
        self.client.post(f"/api/chats/{CHAT}/send",
                         json={"action_id": "now", "kind": "text", "text": "hi"})
        status = lambda: self.client.get("/api/sends/now").json()["status"]
        self.assertEqual(status(), "pending")
        self.client.post("/api/ingest/wa-web/send/ack",
                         headers={"Authorization": f"Bearer {TOKEN}"},
                         json={"acks": [{"action_id": "now", "result": "sent"}]})
        self.assertEqual(status(), "sent")
        self.assertEqual(self.client.get("/api/sends/nope").status_code, 404)

    def test_a_missed_schedule_is_held_too(self):
        self.schedule()
        self.move("s1", -ingest.SEND_STALE_AFTER_S - 60)
        self.assertEqual(self.held(), [("s1", "Later")])
        self.client.post("/api/sends/held/s1/send")
        self.assertEqual(self.pending(), ["s1"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Questions about a thread: What the model is shown, and what the box gets back."""
from __future__ import annotations

import os
import sqlite3
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import server
import thread_qa

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy


class Prompt(unittest.TestCase):
    def test_it_holds_the_messages_the_history_and_the_question(self):
        p = thread_qa.prompt(
            "Climbing", [(0, 0, "Anna", "Sunday at 10?"), (60, 1, None, None)],
            [("Who comes?", "Anna and you.")], "When do we meet?")
        self.assertIn("Anna: Sunday at 10?", p)
        self.assertIn("Me: [media]", p)
        self.assertIn("Question: Who comes?\nAnswer: Anna and you.", p)
        self.assertEqual(p.count("When do we meet?"), 2)


class Endpoint(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("voice_transcripts", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO chats (chat_id, name) VALUES ('g@g.us', 'Climbing')")
        conn.execute("INSERT INTO threads (thread_id, chat_id) VALUES (7, 'g@g.us')")
        for mid, text in ((1, "Sunday at 10?"), (2, None)):
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, thread_id, from_me, ts, "
                "text, is_meta, content_hash) VALUES (?, 'g@g.us', 7, 0, ?, ?, 0, ?)",
                (mid, mid * 60, text, f"h{mid}"))
        conn.execute("INSERT INTO voice_transcripts (msg_id, audio_sha256, text) "
                     "VALUES (2, 'x', 'I bring the rope')")
        conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def ask(self, **body):
        return self.client.post("/api/threads/7/ask", json=body)

    def test_the_model_reads_the_thread_and_its_voice_messages(self):
        with mock.patch.object(server, "_ask_sync", return_value=" At 10. ") as m:
            r = self.ask(question="When?", history=[{"question": "Q", "answer": "A"}])
        self.assertEqual(r.json(), {"answer": "At 10."})
        prompt = m.call_args.args[0]
        self.assertIn("Sunday at 10?", prompt)
        self.assertIn("[voice] I bring the rope", prompt)
        self.assertIn("Question: Q\nAnswer: A", prompt)

    def test_a_failed_call_is_an_error_not_an_answer(self):
        with mock.patch.object(server, "_ask_sync", side_effect=RuntimeError("down")):
            self.assertEqual(self.ask(question="When?").status_code, 502)

    def test_an_empty_question_or_unknown_thread_is_refused(self):
        self.assertEqual(self.ask(question="  ").status_code, 400)
        r = self.client.post("/api/threads/99/ask", json={"question": "When?"})
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()

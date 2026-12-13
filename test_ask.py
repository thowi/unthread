#!/usr/bin/env python3
"""Ask all messages (`ask.py`, `POST /api/ask`): What the model is shown, how
its citations are checked, and what the endpoint returns. No paid call is made:
The model and the query embedding are patched.

    uv run --with pytest pytest test_ask.py
"""
from __future__ import annotations

import json
import re
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import ask
import search_index
import server
from test_search import add_msg, reset_db, unit


class Prompts(unittest.TestCase):
    def test_the_rewrite_holds_the_languages_and_earlier_turns(self):
        p = ask.rewrite_prompt("The chats are roughly 76% German.",
                               [("Who fixed the heating?", "Bob [1].")], "And when?")
        self.assertIn("76% German", p)
        self.assertIn("Question: Who fixed the heating?\nAnswer: Bob.", p)
        self.assertIn("Their question: And when?", p)

    def test_the_answer_prompt_numbers_passages_and_asks_twice(self):
        p = ask.answer_prompt([("Anna", [(1, 0, 0, "Anna", "Dr. Meier"),
                                         (2, 60, 1, None, None)])], [], "Dentist?")
        self.assertIn("[1] Anna · ", p)
        self.assertIn("  1. Anna: Dr. Meier", p)
        self.assertEqual(p.count("Dentist?"), 2)

    def test_queries_are_trimmed_deduplicated_and_never_empty(self):
        self.assertEqual(ask.parse_queries({"queries": [" Zahnarzt ", "zahnarzt", "dentist"]},
                                           "q"), ["Zahnarzt", "dentist"])
        self.assertEqual(ask.parse_queries({"queries": [" "]}, "q"), ["q"])
        self.assertEqual(ask.parse_queries(None, "q"), ["q"])


class Streaming(unittest.TestCase):
    def test_the_answer_grows_with_its_json_and_never_shows_a_cut_escape(self):
        v = {"question_language": "German", "answer": 'Bei "Dr. Meier" \\ \u00fcber\n[1].',
             "citations": []}
        raw = json.dumps(v)
        seen = [ask.answer_so_far(raw[:i]) for i in range(len(raw) + 1)]
        self.assertEqual(seen[0], "")
        self.assertEqual(seen[-1], v["answer"])
        for before, after in zip(seen, seen[1:]):
            self.assertTrue(after.startswith(before), (before, after))


class Citations(unittest.TestCase):
    def test_bad_citations_are_dropped_and_the_markers_renumbered(self):
        v = {"answer": "Dr. Meier [1][2], on Monday [3]. Also [2, 4].",
             "citations": [{"passage": 9, "message": 1}, {"passage": 1, "message": 2},
                           {"passage": 2, "message": 7}, {"passage": 1, "message": 2}]}
        text, cites = ask.parse_answer(v, [3, 2])
        self.assertEqual(cites, [(0, 1), (1, 0)])
        self.assertEqual(text, "Dr. Meier [1], on Monday [2]. Also [1].")

    def test_no_citations_leaves_no_markers(self):
        text, cites = ask.parse_answer({"answer": "Not in the archive [1].",
                                        "citations": []}, [3])
        self.assertEqual((text, cites), ("Not in the archive.", []))


class Endpoint(unittest.TestCase):
    """Anna names the dentist in English, Bob only in German."""

    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        add_msg(self.conn, 1, "anna@s.whatsapp.net", 1000, "any dentist tips?")
        add_msg(self.conn, 2, "anna@s.whatsapp.net", 1060, "Dr. Meier is good")
        add_msg(self.conn, 3, "bob@s.whatsapp.net", 5000, "Zahnarzt Termin morgen")
        fake = {"anna": unit(0), "bob": unit(1)}
        todo = sum((search_index.sync_chat(self.conn, c) for c in
                    ("anna@s.whatsapp.net", "bob@s.whatsapp.net")), [])
        for chat_id, p in todo:
            search_index._upsert(self.conn, chat_id, p,
                                 search_index._blob(fake[chat_id.split("@")[0]]))
        self.conn.commit()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        server.app.state.chunk_cache = None
        self.prompts: list[str] = []

    def llm(self, answer):
        """Patch both model calls. The answer streams as its JSON in pieces
        of a few characters, cut anywhere."""
        def rewrite(_model, _effort, prompt, _schema, _max_tokens):
            self.prompts.append(prompt)
            return {"queries": ["Zahnarzt", "dentist"]}

        def stream(prompt):
            self.prompts.append(prompt)
            if isinstance(answer, Exception):
                raise answer
            raw = json.dumps(answer(prompt) if callable(answer) else answer)
            return (raw[i:i + 5] for i in range(0, len(raw), 5))
        return rewrite, stream

    def cite(self, chat, message, text="x [1]."):
        """An answer citing `message` of `chat`'s passage, numbered as the
        prompt numbered it."""
        def answer(prompt):
            n = int(re.search(rf"\[(\d+)\] {chat} · ", prompt).group(1))
            return {"question_language": "English", "answer": text,
                    "citations": [{"passage": n, "message": message}]}
        return answer

    def post(self, answer, **body):
        """The response and its events as (name, data) pairs."""
        rewrite, stream = self.llm(answer)
        with mock.patch.object(server, "_ask_llm_sync", side_effect=rewrite), \
                mock.patch.object(server, "_answer_stream_sync", side_effect=stream), \
                mock.patch.object(server, "_embed_query",
                                  side_effect=RuntimeError("down")):
            r = self.client.post("/api/ask", json=body,
                                 headers={"Accept-Encoding": "gzip"})
        events = [(m[1], json.loads(m[2])) for m in
                  re.finditer(r"event: (\w+)\ndata: (.*)\n\n", r.text)]
        return r, events

    def done(self, answer, **body):
        r, events = self.post(answer, **body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(events[-1][0], "done", events)
        return events[-1][1]

    def test_both_languages_are_searched_and_citations_resolved(self):
        body = self.done(self.cite("Anna", 2, "Dr. Meier [1]."), question="Which dentist?")
        self.assertEqual(body["queries"], ["Zahnarzt", "dentist"])
        self.assertIn("Zahnarzt Termin", self.prompts[1])
        self.assertIn("any dentist tips", self.prompts[1])
        self.assertEqual(body["answer"], "Dr. Meier [1].")
        self.assertEqual([c["msg_id"] for c in body["citations"]], [2])
        self.assertEqual(set(body["timings_ms"]),
                         {"rewrite", "retrieve", "first_token", "answer", "total"})

    def test_the_stages_then_the_text_as_written_then_the_checked_answer(self):
        text = 'Dr. "Meier" [1], see [7].'
        r, events = self.post(self.cite("Anna", 2, text), question="Which dentist?")
        self.assertEqual(r.headers["content-type"].split(";")[0], "text/event-stream")
        self.assertNotIn("content-encoding", r.headers)
        names = [e for e, _ in events]
        self.assertEqual(names[:3], ["stage"] * 3)
        self.assertEqual([d["stage"] for _, d in events[:3]],
                         ["rewrite", "retrieve", "answer"])
        self.assertEqual(events[1][1]["queries"], ["Zahnarzt", "dentist"])
        self.assertEqual(set(names[3:-1]), {"delta"})
        self.assertGreater(len(names[3:-1]), 1)
        self.assertEqual("".join(d["text"] for _, d in events[3:-1]), text)
        self.assertEqual(events[-1], ("done", mock.ANY))
        self.assertEqual(events[-1][1]["answer"], 'Dr. "Meier" [1], see.')

    def test_a_cited_message_carries_where_it_lives(self):
        [c] = self.done(self.cite("Bob", 1), question="When is the Zahnarzt?")["citations"]
        self.assertEqual((c["chat_id"], c["chat_name"]), ("bob@s.whatsapp.net", "Bob"))
        self.assertEqual((c["msg_id"], c["snippet"], c["thread_id"]),
                         (3, "Zahnarzt Termin morgen", None))

    def test_a_failed_rewrite_still_searches_the_question(self):
        answer = {"question_language": "English", "answer": "x", "citations": []}
        with mock.patch.object(server, "_rewrite_sync", side_effect=RuntimeError("x")):
            body = self.done(answer, question="dentist?")
        self.assertEqual(body["queries"], ["dentist?"])

    def test_a_failed_answer_ends_the_stream_with_an_error(self):
        r, events = self.post(RuntimeError("down"), question="x?")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(events[-1], ("error", {"detail": "could not get an answer"}))

    def test_an_empty_question_is_refused(self):
        self.assertEqual(self.post({}, question="  ")[0].status_code, 400)

if __name__ == "__main__":
    unittest.main()

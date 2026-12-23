#!/usr/bin/env python3
"""One search (`search.py`, `GET /api/search`, `search_index.py`).

What the passages are, how the two retrievers merge, and what the endpoint does
when the index lags behind the messages or a paid call fails. No paid call is
made: The query embedding and the re-ranker are patched.

    uv run --with pytest pytest test_search.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient

import search
import search_index
import server
from config import EMBED_DIM, SEARCH_GAP_S, SEARCH_MAX_MSGS

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy


def _r(mid, ts, body="x", sender="Ann", from_me=0):
    return (mid, ts, from_me, sender, body)


class Passages(unittest.TestCase):
    def test_a_quiet_gap_starts_a_new_passage(self):
        rows = [_r(1, 0), _r(2, 60), _r(3, 60 + SEARCH_GAP_S + 1)]
        self.assertEqual([[r[0] for r in p] for p in search.passages(rows)], [[1, 2], [3]])

    def test_a_long_burst_is_capped(self):
        rows = [_r(i, i) for i in range(SEARCH_MAX_MSGS + 3)]
        self.assertEqual([len(p) for p in search.passages(rows)], [SEARCH_MAX_MSGS, 3])

    def test_new_messages_only_move_the_last_passage(self):
        rows = [_r(1, 0), _r(2, 10 * SEARCH_GAP_S), _r(3, 10 * SEARCH_GAP_S + 5)]
        before = search.passages(rows[:2])
        after = search.passages(rows)
        self.assertEqual(before[0], after[0])


class Matching(unittest.TestCase):
    def test_any_word_matches_and_long_words_as_prefixes(self):
        self.assertEqual(search.fts_any("the dentist?"), '"the" OR "dentist"*')

    def test_fts_syntax_cannot_be_injected(self):
        self.assertNotIn("NEAR(", search.fts_any('NEAR("a" "b")'))

    def test_rrf_rewards_what_both_retrievers_found(self):
        self.assertEqual(search.rrf(["a", "b"], ["c", "b"])[0], "b")

    def test_mark_wraps_words_and_their_endings(self):
        self.assertEqual(search.mark("Zahnärzte in Bern", "zahnärzt bern"),
                         "[Zahnärzte] in [Bern]")

    def test_rerank_answer_is_bounded_and_deduplicated(self):
        v = {"hits": [{"passage": 2, "message": 9}, {"passage": 2, "message": 1},
                      {"passage": 7, "message": 1}, {"passage": 1, "message": 2}]}
        self.assertEqual(search.parse_rerank(v, [3, 4]), [(1, 0), (0, 1)])

    def test_window_centres_on_the_nearest_message_with_text(self):
        rows = [_r(i, i) for i in range(6)] + [_r(6, 6, body=None)]
        self.assertEqual([r[0] for r in search.window(rows, 6)], [3, 4, 5])


def reset_db():
    conn = sqlite3.connect(DB)
    for t in ("search_chunks", "voice_transcripts", "image_descriptions", "message_triage", "messages", "threads", "chats"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    return conn


def add_msg(conn, msg_id, chat_id, ts, text):
    conn.execute("INSERT OR IGNORE INTO chats (chat_id, name, in_scope) VALUES (?, ?, 0)",
                 (chat_id, chat_id.split("@")[0].title()))
    conn.execute(
        "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
        "content_hash) VALUES (?, ?, 0, ?, ?, 0, ?)",
        (msg_id, chat_id, ts, text, f"h{msg_id}"))
    conn.commit()


def add_voice(conn, msg_id, chat_id, ts, text, summary=None):
    add_msg(conn, msg_id, chat_id, ts, None)
    conn.execute("INSERT INTO voice_transcripts (msg_id, audio_sha256, text, summary) "
                 "VALUES (?, ?, ?, ?)", (msg_id, f"a{msg_id}", text, summary))
    conn.commit()


def add_image(conn, msg_id, chat_id, ts, description, text=None, caption=None):
    add_msg(conn, msg_id, chat_id, ts, None)
    conn.execute("UPDATE messages SET caption = ? WHERE msg_id = ?", (caption, msg_id))
    conn.execute("INSERT INTO image_descriptions (msg_id, image_sha256, description, text) "
                 "VALUES (?, ?, ?, ?)", (msg_id, f"i{msg_id}", description, text))
    conn.commit()


def unit(i):
    v = np.zeros(EMBED_DIM, dtype="float32")
    v[i] = 1
    return v


class Endpoint(unittest.TestCase):
    """Two chats: One says "dentist", the other only means it."""

    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        add_msg(self.conn, 1, "anna@s.whatsapp.net", 1000, "any dentist tips?")
        add_msg(self.conn, 2, "anna@s.whatsapp.net", 1060, "Dr. Meier is good")
        add_msg(self.conn, 3, "bob@s.whatsapp.net", 5000, "Zahnarzt Termin morgen")
        # Index both chats with fake vectors: Anna along axis 0, Bob axis 1.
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

    def get(self, q, qv=None, **params):
        embed = (mock.patch.object(server, "_embed_query", return_value=qv)
                 if qv is not None else
                 mock.patch.object(server, "_embed_query", side_effect=RuntimeError("down")))
        with embed:
            r = self.client.get("/api/search", params={"q": q, **params})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def chats(self, page):
        return [h["chat_id"].split("@")[0] for h in page["hits"]]

    def test_the_meaning_finds_a_chat_that_shares_no_word(self):
        page = self.get("dentist", qv=unit(1))
        self.assertEqual(set(self.chats(page)), {"anna", "bob"})

    def test_the_words_still_answer_when_the_embedding_fails(self):
        page = self.get("dentist")
        self.assertEqual(self.chats(page), ["anna"])
        self.assertEqual(page["hits"][0]["msg_id"], 1)
        self.assertIn("[dentist]", page["hits"][0]["lines"][0]["body"])

    def test_a_message_newer_than_the_index_is_found_by_its_words(self):
        add_msg(self.conn, 4, "carl@s.whatsapp.net", 9000, "dentist appointment")
        page = self.get("appointment")
        self.assertEqual((self.chats(page), page["hits"][0]["msg_id"]), (["carl"], 4))

    def test_a_voice_message_is_found_by_its_words(self):
        add_voice(self.conn, 4, "carl@s.whatsapp.net", 9000, "the plumber comes Monday")
        page = self.get("plumber")
        self.assertEqual((self.chats(page), page["hits"][0]["msg_id"]), (["carl"], 4))
        self.assertIn("[plumber]", page["hits"][0]["lines"][0]["body"])

    def test_an_image_is_found_by_what_it_shows_and_by_its_text(self):
        add_image(self.conn, 4, "carl@s.whatsapp.net", 9000,
                  "Poster for a concert", "Doors open 20:00", caption="Coming?")
        for q in ("poster", "doors"):
            page = self.get(q)
            self.assertEqual((self.chats(page), page["hits"][0]["msg_id"]), (["carl"], 4))
        self.assertEqual(page["hits"][0]["lines"][0]["body"],
                         "Coming?\nImage: Poster for a concert\n[Doors] open 20:00")

    def test_a_new_transcript_replaces_the_old_words(self):
        add_voice(self.conn, 4, "carl@s.whatsapp.net", 9000, "the plumber comes Monday")
        self.conn.execute("UPDATE voice_transcripts SET text = 'the painter' "
                          "WHERE msg_id = 4")
        self.conn.commit()
        self.assertEqual(self.chats(self.get("plumber")), [])
        self.assertEqual(self.chats(self.get("painter")), ["carl"])

    def test_the_reranker_filters_and_orders(self):
        with mock.patch.object(server, "_rerank_sync",
                               return_value={"hits": [{"passage": 2, "message": 1}]}):
            page = self.get("dentist", qv=unit(1), rerank="true")
        self.assertTrue(page["reranked"])
        self.assertEqual(len(page["hits"]), 1)

    def test_a_failed_rerank_keeps_the_merged_order(self):
        with mock.patch.object(server, "_rerank_sync", side_effect=RuntimeError("x")):
            page = self.get("dentist", qv=unit(1), rerank="true")
        self.assertFalse(page["reranked"])
        self.assertEqual(len(page["hits"]), 2)


class Index(unittest.TestCase):
    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)

    def test_an_unchanged_passage_is_not_embedded_again(self):
        add_msg(self.conn, 1, "anna@s.whatsapp.net", 1000, "hello")
        todo = search_index.sync_chat(self.conn, "anna@s.whatsapp.net")
        chat_id, p = todo[0]
        search_index._upsert(self.conn, chat_id, p, search_index._blob(unit(0)))
        self.conn.commit()
        self.assertEqual(search_index.sync_chat(self.conn, "anna@s.whatsapp.net"), [])

    def test_a_transcript_is_embedded_with_its_summary_first(self):
        add_voice(self.conn, 1, "anna@s.whatsapp.net", 1000, "um so the plumber",
                  "Plumber is booked.")
        [(_chat, p)] = search_index.sync_chat(self.conn, "anna@s.whatsapp.net")
        self.assertIn("Plumber is booked.\num so the plumber", p[5])

    def test_a_passage_the_cut_no_longer_makes_is_dropped(self):
        add_msg(self.conn, 1, "anna@s.whatsapp.net", 1000, "hello")
        chat_id, p = search_index.sync_chat(self.conn, "anna@s.whatsapp.net")[0]
        search_index._upsert(self.conn, chat_id, p, search_index._blob(unit(0)))
        self.conn.execute("DELETE FROM messages")
        self.conn.commit()
        search_index.sync_chat(self.conn, "anna@s.whatsapp.net")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM search_chunks").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()

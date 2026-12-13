#!/usr/bin/env python3
"""Tests for languages.py: The corpus's own languages, as a line for a prompt.

The gates are what these pin down. A share that slips through turns into terms
the expander spends its budget on, in a language nobody in this archive writes.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import languages

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

DE = "Können wir uns morgen Nachmittag treffen und das kurz besprechen?"
EN = "Can we meet tomorrow afternoon and talk this through quickly?"
FR = "Est-ce que nous pouvons nous voir demain pour en discuter?"
GSW = "Hoi zäme, ich chum nöd zum Znacht, gseh mer öppis am Samschtig?"


def make_db(bodies: list[str]) -> sqlite3.Connection:
    """In-memory DB on the real schema, holding `bodies` as messages."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute("INSERT INTO chats (chat_id, name) VALUES ('g1@g.us', 'Team')")
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta) "
        "VALUES (?, 'g1@g.us', 0, ?, ?, 0)",
        [(i, 1000 + i, b) for i, b in enumerate(bodies, 1)])
    conn.commit()
    return conn


class TestClassify(unittest.TestCase):
    def langs(self, bodies):
        return [lang for lang, _, _ in languages._classify(bodies)]

    def test_shares_come_out_biggest_first(self):
        counts = languages._classify([DE] * 30 + [EN] * 10)
        self.assertEqual([c[0] for c in counts], ["de", "en"])
        self.assertAlmostEqual(counts[0][2], 0.75)

    def test_a_language_under_two_percent_is_noise(self):
        # The tail py3langid produces unrestricted: Never above 0.3% against a
        # real second language at 21.9%. Restricting the candidate set instead
        # would just move the parochialism.
        self.assertEqual(self.langs([DE] * 300 + [EN] * 100 + [FR] * 5), ["de", "en"])

    def test_a_language_under_five_messages_is_a_fluke(self):
        # A bare percentage degenerates at small n: 2% of 40 messages is one
        # forwarded line.
        self.assertEqual(self.langs([DE] * 40 + [FR] * 1), ["de"])

    def test_only_the_top_three_survive(self):
        counts = self.langs([DE] * 40 + [EN] * 30 + [FR] * 20
                            + ["Podemos vernos mañana por la tarde para hablarlo?"] * 10)
        self.assertEqual(len(counts), 3)

    def test_swiss_german_is_a_flag_not_a_share(self):
        # No detector has a `gsw` class, and both fold it into German, which is
        # right for the share. The flag is the part they cannot give us.
        counts = languages._classify([GSW] * 10 + [EN] * 10)
        self.assertIn("gsw", [c[0] for c in counts])
        self.assertNotIn("gsw", [c[0] for c in counts[:-1]])

    def test_an_empty_corpus_classifies_to_nothing(self):
        self.assertEqual(languages._classify([]), [])


class TestSentence(unittest.TestCase):
    def test_two_languages_read_as_prose(self):
        self.assertEqual(
            languages._sentence([("de", 780, 0.78), ("en", 210, 0.21)]),
            "The chats are roughly 78% German and 21% English.")

    def test_swiss_german_qualifies_german_rather_than_listing_itself(self):
        self.assertEqual(
            languages._sentence([("de", 780, 0.78), ("en", 210, 0.21),
                                 ("gsw", 40, 0.04)]),
            "The chats are roughly 78% German (Swiss German spellings occur) "
            "and 21% English.")

    def test_three_languages_are_comma_separated(self):
        self.assertEqual(
            languages._sentence([("de", 5, 0.5), ("en", 3, 0.3), ("fr", 2, 0.2)]),
            "The chats are roughly 50% German, 30% English and 20% French.")

    def test_nothing_measured_falls_back_to_english(self):
        # Never to this archive's own German-and-English: That is the worst
        # possible hint for the fresh Spanish-speaking user this case exists for.
        self.assertEqual(languages._sentence([]), "The chats are in English.")


class TestCorpusLanguages(unittest.TestCase):
    def test_reads_the_corpus_and_caches_the_counts(self):
        conn = make_db([DE] * 30 + [EN] * 10)
        self.assertEqual(languages.corpus_languages(conn),
                         "The chats are roughly 75% German and 25% English.")
        stored = conn.execute(
            "SELECT lang, msgs FROM corpus_languages ORDER BY share DESC").fetchall()
        self.assertEqual([tuple(r) for r in stored], [("de", 30), ("en", 10)])

    def test_a_second_read_does_not_reclassify(self):
        conn = make_db([DE] * 30 + [EN] * 10)
        languages.corpus_languages(conn)
        with mock.patch.object(languages, "_classify") as m:
            languages.corpus_languages(conn)
        m.assert_not_called()

    def test_counts_older_than_the_ttl_are_recomputed(self):
        conn = make_db([DE] * 30 + [EN] * 10)
        languages.corpus_languages(conn)
        conn.execute("UPDATE corpus_languages SET computed_at = datetime('now', '-2 hours')")
        conn.commit()
        with mock.patch.object(languages, "_classify", return_value=[("fr", 40, 1.0)]):
            self.assertEqual(languages.corpus_languages(conn),
                             "The chats are roughly 100% French.")

    def test_messages_too_short_to_classify_are_left_out(self):
        # Below ~25 characters every detector is guessing.
        conn = make_db([DE] * 30 + ["ok super danke"] * 50)
        languages.corpus_languages(conn)
        n = conn.execute("SELECT SUM(msgs) FROM corpus_languages").fetchone()[0]
        self.assertEqual(n, 30)

    def test_system_messages_are_not_conversation(self):
        conn = make_db([DE] * 30)
        conn.execute("UPDATE messages SET is_meta = 1 WHERE msg_id <= 25")
        conn.commit()
        languages.corpus_languages(conn)
        n = conn.execute("SELECT SUM(msgs) FROM corpus_languages").fetchone()[0]
        self.assertEqual(n, 5)

    def test_a_db_without_the_table_answers_without_caching(self):
        # An unmigrated DB must not silently ship the English fallback: A wrong
        # hint costs recall, where recomputing every read only costs a second.
        conn = make_db([DE] * 30 + [EN] * 10)
        conn.execute("DROP TABLE corpus_languages")
        conn.commit()
        self.assertEqual(languages.corpus_languages(conn),
                         "The chats are roughly 75% German and 25% English.")

    def test_an_empty_corpus_gets_english(self):
        self.assertEqual(languages.corpus_languages(make_db([])),
                         "The chats are in English.")

    def test_a_read_only_caller_still_gets_an_answer(self):
        # Some callers hold a read-only connection. Degrade to the computed
        # value rather than raising in the middle of an expansion.
        path = os.path.join(tempfile.mkdtemp(), "ro.db")
        src = make_db([DE] * 30 + [EN] * 10)
        with sqlite3.connect(path) as dst:
            src.backup(dst)
        ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.addCleanup(ro.close)
        self.assertEqual(languages.corpus_languages(ro),
                         "The chats are roughly 75% German and 25% English.")


if __name__ == "__main__":
    unittest.main()

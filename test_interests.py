#!/usr/bin/env python3
"""Tests for interests.py: The recall/judge pipeline behind tracked Interests.

No API calls: `_call_json` is the single seam every LLM call goes through, so
patching it exercises the real expansion caching and the real verdict parsing
without a client.

    uv run pytest test_interests.py
"""
from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import interests
import migrate

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")
_LANGS = "The chats are roughly 78% German and 21% English."
_JUDGE_ITEM = interests._JUDGE_SCHEMA["properties"]["results"]["items"]


def make_db() -> sqlite3.Connection:
    """In-memory DB on the real schema, with a small fixture corpus."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute("INSERT INTO chats (chat_id, name) VALUES ('g1@g.us', 'Team')")
    conn.execute("INSERT INTO contacts (jid_key, name) VALUES ('4179', 'Alex')")
    rows = [
        # msg_id, from_me, sender, ts, text, is_meta
        (1, 0, "4179", 1000, "Anybody has a contact into Northwind?", 0),
        (2, 0, "4179", 1001, "we should grab a Kaffee", 0),
        (3, 1, None, 1002, "I work at Northwind now", 0),
        (4, 0, "4179", 1003, "Alex joined using this group's invite link", 1),
        (5, 0, "4179", 1004, None, 0),          # media-only, no body
    ]
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, from_me, sender, ts, text, is_meta) "
        "VALUES (?, 'g1@g.us', ?, ?, ?, ?, ?)",
        [(m[0], m[1], m[2], m[3], m[4], m[5]) for m in rows])
    conn.commit()
    return conn


def add_interest(conn, label="Northwind", desc="questions about Northwind") -> sqlite3.Row:
    cur = conn.execute(
        "INSERT INTO interests (label, description, subscribed) VALUES (?,?,1)",
        (label, desc))
    return conn.execute("SELECT * FROM interests WHERE interest_id=?",
                        (cur.lastrowid,)).fetchone()


class TestFtsQuery(unittest.TestCase):
    def test_plain_terms_are_quoted(self):
        self.assertEqual(interests.fts_query(["Northwind"]), '"Northwind"')

    def test_prefix_star_stays_outside_the_quotes(self):
        # FTS5 prefix syntax is "Kaffee"*: A star inside the quotes is a literal.
        self.assertEqual(interests.fts_query(["Kaffee*"]), '"Kaffee"*')

    def test_terms_are_ored(self):
        self.assertEqual(interests.fts_query(["a", "b*"]), '"a" OR "b"*')

    def test_embedded_quotes_cannot_break_out(self):
        self.assertEqual(interests.fts_query(['say "hi"']), '"say hi"')


class TestExpansion(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)

    def test_expansion_is_cached_after_the_first_call(self):
        with mock.patch.object(interests, "_call_json",
                               return_value=["Northwind", "northwind.io"]) as m:
            first = interests.expand_terms(self.conn, None, self.interest)
            second = interests.expand_terms(self.conn, None, self.interest)
        self.assertEqual(first, second)
        self.assertEqual(m.call_count, 1, "the second call must come from cache")

    def test_a_prose_edit_re_expands(self):
        with mock.patch.object(interests, "_call_json", return_value=["old"]):
            interests.expand_terms(self.conn, None, self.interest)
        self.conn.execute(
            "UPDATE interests SET version = 2 WHERE interest_id = ?",
            (self.interest["interest_id"],))
        edited = self.conn.execute(
            "SELECT * FROM interests WHERE interest_id=?",
            (self.interest["interest_id"],)).fetchone()
        with mock.patch.object(interests, "_call_json", return_value=["new"]) as m:
            terms = interests.expand_terms(self.conn, None, edited)
        self.assertEqual(terms, ["new"])
        self.assertEqual(m.call_count, 1)

    def test_the_call_is_schema_constrained_and_token_capped(self):
        # Unconstrained, flash-lite once emitted 269 KB of unterminated string
        # and twice timed out at 504. Both bounds must reach the API call.
        with mock.patch.object(interests, "_call_json", return_value=["x"]) as m:
            interests.expand_terms(self.conn, None, self.interest)
        _client, _prompt, key, schema, max_tokens = m.call_args.args
        self.assertEqual(key, "terms")
        self.assertEqual(schema["required"], ["terms"])
        self.assertGreater(max_tokens, 0)

    def test_the_term_limit_is_in_the_schema_not_just_the_slice(self):
        # Slicing the parsed list is too late: An unbounded array runs past
        # max_output_tokens, and the truncated JSON parses to nothing at all.
        with mock.patch.object(interests, "_call_json", return_value=["x"]) as m:
            interests.expand_terms(self.conn, None, self.interest)
        schema = m.call_args.args[3]
        self.assertEqual(schema["properties"]["terms"]["maxItems"],
                         interests.INTEREST_MAX_TERMS)

    def test_a_failed_expansion_stores_nothing(self):
        with mock.patch.object(interests, "_call_json", return_value=None):
            self.assertEqual(interests.expand_terms(self.conn, None, self.interest), [])
        n = self.conn.execute("SELECT COUNT(*) FROM interest_terms").fetchone()[0]
        self.assertEqual(n, 0)

    def _failed_version(self):
        return self.conn.execute(
            "SELECT expand_failed_version FROM interests WHERE interest_id=?",
            (self.interest["interest_id"],)).fetchone()[0]

    def test_a_failed_expansion_is_recorded_on_the_interest(self):
        # Without this the interest searches for nothing and shows an empty feed
        # that is indistinguishable from an honest "nothing matched".
        with mock.patch.object(interests, "_call_json", return_value=None):
            interests.expand_terms(self.conn, None, self.interest)
        self.assertEqual(self._failed_version(), self.interest["version"])

    def test_a_later_success_clears_the_recorded_failure(self):
        with mock.patch.object(interests, "_call_json", return_value=None):
            interests.expand_terms(self.conn, None, self.interest)
        with mock.patch.object(interests, "_call_json", return_value=["Northwind"]):
            interests.expand_terms(self.conn, None, self.interest)
        self.assertIsNone(self._failed_version())


def _resp(text: str, finish=None):
    """A generate_content response, optionally cut off at the token cap."""
    return mock.Mock(text=text, usage_metadata=None,
                     candidates=[mock.Mock(finish_reason=finish)])


class TestCallJson(unittest.TestCase):
    """The retry that separates "cut off" from "wrong": See task 133."""

    def setUp(self):
        from google.genai import types
        self.cut = types.FinishReason.MAX_TOKENS
        self.client = mock.Mock()

    def caps(self):
        return [c.kwargs["config"].max_output_tokens
                for c in self.client.models.generate_content.call_args_list]

    def test_a_truncated_response_retries_once_at_double_the_cap(self):
        self.client.models.generate_content.side_effect = [
            _resp("", self.cut), _resp('{"terms": ["Northwind"]}')]
        out = interests._call_json(self.client, "p", "terms", {}, 4000)
        self.assertEqual(out, ["Northwind"])
        self.assertEqual(self.caps(), [4000, 8000])

    def test_a_complete_response_is_not_retried(self):
        self.client.models.generate_content.return_value = _resp('{"terms": []}')
        self.assertEqual(interests._call_json(self.client, "p", "terms", {}, 4000), [])
        self.assertEqual(self.caps(), [4000])

    def test_a_second_truncation_gives_up_rather_than_loop(self):
        self.client.models.generate_content.return_value = _resp("", self.cut)
        self.assertIsNone(interests._call_json(self.client, "p", "terms", {}, 4000))
        self.assertEqual(self.caps(), [4000, 8000])


class TestCandidates(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def test_finds_the_match(self):
        rows = interests.candidates(self.conn, ["Northwind"])
        self.assertEqual({r["msg_id"] for r in rows}, {1, 3})

    def test_meta_rows_are_excluded(self):
        # msg 4 is a system notice mentioning the group. Never conversation.
        rows = interests.candidates(self.conn, ["invite"])
        self.assertEqual(rows, [])

    def test_prefix_terms_catch_german_compounds(self):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta) "
            "VALUES (6, 'g1@g.us', 0, 1005, 'die Kaffeemaschine ist kaputt', 0)")
        self.conn.commit()
        got = {r["msg_id"] for r in interests.candidates(self.conn, ["Kaffee*"])}
        self.assertEqual(got, {2, 6})
        # And the bare term does NOT, which is why expansion emits the star.
        bare = {r["msg_id"] for r in interests.candidates(self.conn, ["Kaffee"])}
        self.assertEqual(bare, {2})

    def test_own_messages_are_eligible(self):
        rows = interests.candidates(self.conn, ["Northwind"])
        self.assertIn(1, [r["msg_id"] for r in rows if r["from_me"] == 0])
        self.assertIn(3, [r["msg_id"] for r in rows if r["from_me"] == 1])

    def test_sender_name_resolves_from_contacts(self):
        row = [r for r in interests.candidates(self.conn, ["Northwind"])
               if r["msg_id"] == 1][0]
        self.assertEqual(row["sender_name"], "Alex")

    def test_empty_terms_match_nothing(self):
        self.assertEqual(interests.candidates(self.conn, []), [])


class TestUnjudged(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.rows = interests.candidates(self.conn, ["Northwind"])

    def _judge_all(self):
        self.conn.executemany(
            "INSERT INTO interest_hits "
            "(interest_id, msg_id, version, verdict, body_hash) VALUES (?,?,1,1,?)",
            [(self.interest["interest_id"], r["msg_id"],
              interests.body_hash(r["body"])) for r in self.rows])
        self.conn.commit()

    def test_everything_is_unjudged_at_first(self):
        self.assertEqual(len(interests.unjudged(self.conn, self.interest, self.rows)),
                         len(self.rows))

    def test_judged_messages_are_skipped(self):
        self._judge_all()
        self.assertEqual(interests.unjudged(self.conn, self.interest, self.rows), [])

    def test_an_edited_message_is_re_judged(self):
        self._judge_all()
        self.conn.execute(
            "UPDATE messages SET text = 'actually I meant Northwind AG' WHERE msg_id = 1")
        self.conn.commit()
        again = interests.unjudged(
            self.conn, self.interest, interests.candidates(self.conn, ["Northwind"]))
        self.assertEqual([r["msg_id"] for r in again], [1])


class TestList(unittest.TestCase):
    """`--list` reads interest_hits.judged_at, which nothing read before."""

    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)

    def judge(self, msg_id, verdict, judged_at):
        self.conn.execute(
            "INSERT INTO interest_hits (interest_id, msg_id, version, verdict, "
            "judged_at) VALUES (?,?,1,?,?)",
            (self.interest["interest_id"], msg_id, verdict, judged_at))
        self.conn.commit()

    # The row is `flag id label source hits recent`, and `recent` is blank when
    # zero, so read the two count columns off the END, and keep the blank.
    def counts(self) -> tuple[str, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            interests.cmd_list(self.conn)
        row = buf.getvalue().splitlines()[-1]
        return row[-12:-6].strip(), row[-6:].strip()

    def test_recent_counts_only_what_the_last_week_judged(self):
        self.judge(1, 1, "2020-01-01 00:00:00")
        self.judge(2, 1, "2020-01-01 00:00:00")
        self.conn.execute("UPDATE interest_hits SET judged_at = "
                          "datetime('now', '-1 days') WHERE msg_id = 2")
        self.conn.commit()
        self.assertEqual(self.counts(), ("2", "1"))

    def test_rejects_are_judged_but_never_recent(self):
        # A reject cost money and moved interest_hits, but it is not something
        # the reader was shown, so it belongs in neither column here.
        self.judge(1, 0, "2020-01-01 00:00:00")
        self.conn.execute("UPDATE interest_hits SET judged_at = datetime('now')")
        self.conn.commit()
        self.assertEqual(self.counts(), ("0", ""))

    def test_nothing_recent_prints_blank_rather_than_zero(self):
        # A column of zeroes hides the one interest that actually moved.
        self.judge(1, 1, "2020-01-01 00:00:00")
        self.assertEqual(self.counts(), ("1", ""))


class TestContextWindows(unittest.TestCase):
    """Decision 14: The judge sees each candidate in its conversation."""

    def setUp(self):
        self.conn = make_db()

    def window(self, term, msg_id):
        rows = interests.candidates(self.conn, [term])
        return [r["msg_id"]
                for r in interests.context_windows(self.conn, rows)[msg_id]]

    def test_the_candidate_sits_between_its_neighbours(self):
        # msg 4 is a join notice and msg 5 has no body, so neither is context:
        # the reader never sees them and they carry no subject either.
        self.assertEqual(self.window("Kaffee", 2), [1, 2, 3])

    def test_a_window_at_the_edge_of_the_chat_is_simply_shorter(self):
        self.assertEqual(self.window("Northwind", 1), [1, 2, 3])

    def test_a_same_second_neighbour_lands_on_one_side_only(self):
        # Ties on ts are common in this corpus. Ordered on ts alone, msg 6 would
        # be both "before" and "after" msg 3: Duplicated in the one position
        # where context matters most.
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, from_me, sender, ts, text, "
            "is_meta) VALUES (6, 'g1@g.us', 0, '4179', 1002, 'same second', 0)")
        self.conn.commit()
        self.assertEqual(self.window("Northwind", 3), [1, 2, 3, 6])

    # --- the gap cut: A neighbour has to be part of the same conversation ---

    def gapped(self, *offsets: int) -> list[int]:
        """Put a 'Wohnung' candidate in a fresh chat at t=0, with neighbours at
        the given offsets, and return the window it gets. Ids run in ts order."""
        self.conn.execute("INSERT INTO chats (chat_id, name) VALUES ('g2@g.us','B')")
        rows = sorted([*offsets, 0])
        for n, off in enumerate(rows):
            self.conn.execute(
                "INSERT INTO messages (msg_id, chat_id, from_me, sender, ts, "
                "text, is_meta) VALUES (?, 'g2@g.us', 0, '4179', ?, ?, 0)",
                (10 + n, 200000 + off,
                 "Wohnung zu vermieten" if off == 0 else f"chatter {n}"))
        self.conn.commit()
        return self.window("Wohnung", 10 + rows.index(0))

    def test_a_neighbour_across_a_silence_is_dropped(self):
        # The newhome.ch failure: Neighbours 31h back and 3h forward, judged as
        # "General chat about football" because that is what they were.
        self.assertEqual(self.gapped(-113000, -112000, 11000, 12000), [12])

    def test_a_continuous_exchange_stays_whole_past_the_gap(self):
        # Both neighbours are more than _CTX_GAP from the candidate, and neither
        # is more than _CTX_GAP from the message before it. The cut is on the
        # conversation's silences, not on distance from the match.
        self.assertEqual(self.gapped(-3000, -1500, 1500, 3000),
                         [10, 11, 12, 13, 14])

    def test_the_walk_stops_at_the_silence_it_finds_first(self):
        # The outer neighbour is 60s from the inner one, but the inner one is
        # already across a silence. Nothing beyond a break is reachable.
        self.assertEqual(self.gapped(3000, 3060), [10])

    def test_a_candidate_with_silence_on_both_sides_is_judged_bare(self):
        # Which is what it was before decision 14: The right answer when there
        # is no conversation around it to read.
        self.assertEqual(self.gapped(-4000, 4000), [11])


class TestJudge(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.rows = interests.candidates(self.conn, ["Northwind"])
        self.context = interests.context_windows(self.conn, self.rows)

    def _judge(self):
        return interests.judge(None, self.interest, self.rows, _LANGS,
                               self.context)

    def test_parses_verdicts_and_subjects(self):
        payload = [{"id": 1, "subject": "asking for a contact", "match": True},
                   {"id": 3, "subject": "just a statement", "match": False}]
        with mock.patch.object(interests, "_call_json", return_value=payload):
            out = self._judge()
        self.assertEqual(out[1], (True, "asking for a contact"))
        self.assertEqual(out[3], (False, "just a statement"))

    def test_the_subject_is_asked_for_before_the_verdict(self):
        # Schema order is the forcing function, not decoration: A field emitted
        # after `match` can only rationalize a verdict already made.
        props = _JUDGE_ITEM["properties"]
        self.assertEqual(list(props), ["id", "subject", "match"])
        self.assertEqual(_JUDGE_ITEM["required"], ["id", "subject", "match"])

    def test_the_readers_labels_stay_out_of_the_prompt(self):
        # Decision 25: Accuracy must not be a function of how much the reader
        # has rated lately, or it decays the moment they stop. Labels are the
        # measurement (`--score`), never an input to what they measure.
        self.conn.execute(
            "INSERT INTO interest_feedback (interest_id, msg_id, label, reason) "
            "VALUES (?,1,0,?)",
            (self.interest["interest_id"], "really about hiring"))
        self.conn.commit()
        seen = {}
        with mock.patch.object(interests, "_call_json",
                               side_effect=lambda c, p, *a: seen.update(p=p)):
            self._judge()
        self.assertNotIn("really about hiring", seen["p"])

    def test_ids_outside_the_batch_are_dropped(self):
        # A hallucinated id must never be written against another message.
        payload = [{"id": 999, "subject": "nope", "match": True}]
        with mock.patch.object(interests, "_call_json", return_value=payload):
            self.assertEqual(self._judge(), {})

    def test_context_is_never_mistaken_for_a_candidate(self):
        # msg 2 rides along as context for msg 1 and msg 3. A verdict on it is
        # a verdict on a message this batch was not judging.
        payload = [{"id": 2, "subject": "coffee, not Northwind", "match": True}]
        with mock.patch.object(interests, "_call_json", return_value=payload):
            self.assertEqual(self._judge(), {})

    def test_malformed_entries_are_skipped_not_fatal(self):
        payload = [{"id": "x", "match": True}, "garbage",
                   {"id": 1, "subject": "ok", "match": True}]
        with mock.patch.object(interests, "_call_json", return_value=payload):
            self.assertEqual(list(self._judge()), [1])

    def test_a_failed_call_judges_nothing(self):
        with mock.patch.object(interests, "_call_json", return_value=None):
            self.assertEqual(self._judge(), {})

    def test_the_prompt_marks_the_candidate_among_its_context(self):
        seen = {}

        def fake(_client, prompt, *_a):
            seen["prompt"] = prompt
            return []

        with mock.patch.object(interests, "_call_json", side_effect=fake):
            self._judge()
        self.assertIn("> Alex: Anybody has a contact into Northwind?",
                      seen["prompt"])
        self.assertIn("  Alex: we should grab a Kaffee", seen["prompt"],
                      "the neighbour must be present, and unmarked")


class TestRunInterest(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.budget = interests.RunBudget(900, 8)
        self.limiter = interests.RateLimiter(rpm=0)

    def test_writes_verdicts_including_rejects(self):
        def fake(_client, prompt, key, _schema, _max_tokens):
            if key == "terms":
                return ["Northwind"]
            return [{"id": 1, "subject": "asks for a contact", "match": True},
                    {"id": 3, "subject": "not a question", "match": False}]
        with mock.patch.object(interests, "_call_json", side_effect=fake):
            accepted, judged = interests.run_interest(
                self.conn, None, self.interest, self.budget, self.limiter)
        self.assertEqual((accepted, judged), (1, 2))
        rows = dict(self.conn.execute(
            "SELECT msg_id, verdict FROM interest_hits").fetchall())
        self.assertEqual(rows, {1: 1, 3: 0},
                         "rejects must be cached too, or every run re-judges them")

    def test_dry_run_judges_nothing(self):
        with mock.patch.object(interests, "_call_json", return_value=["Northwind"]):
            interests.run_interest(self.conn, None, self.interest, self.budget,
                                   self.limiter, dry_run=True)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM interest_hits").fetchone()[0], 0)

    def test_a_runaway_term_refuses_to_judge(self):
        # The spend guard: A term matching more than the ceiling costs real money,
        # so the run reports the count and judges nothing.
        def fake(_client, prompt, key, _schema, _max_tokens):
            if key == "terms":
                return ["Northwind"]
            raise AssertionError("must not reach the judge")
        with mock.patch.object(interests, "INTEREST_MAX_CANDIDATES", 1), \
                mock.patch.object(interests, "_call_json", side_effect=fake):
            accepted, judged = interests.run_interest(
                self.conn, None, self.interest, self.budget, self.limiter)
        self.assertEqual((accepted, judged), (0, 0))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM interest_hits").fetchone()[0], 0)

    def test_no_terms_means_no_work(self):
        with mock.patch.object(interests, "_call_json", return_value=None):
            self.assertEqual(
                interests.run_interest(self.conn, None, self.interest,
                                       self.budget, self.limiter), (0, 0))

    def test_a_capped_pass_never_drops_a_term(self):
        # A capped pass has judged the newest slice of the archive, which is the
        # wrong sample to condemn a term on for good.
        with mock.patch.object(interests, "trim_weak_terms") as trim, \
                mock.patch.object(interests, "_call_json", return_value=["Northwind"]):
            interests.run_interest(self.conn, None, self.interest, self.budget,
                                   self.limiter, dry_run=True, limit=10)
        trim.assert_not_called()

    def test_a_full_pass_drops_the_terms_the_verdicts_condemn(self):
        def fake(_client, _prompt, key, _schema, _max):
            return ["Northwind", "noise"] if key == "terms" else []
        with mock.patch.object(interests, "trim_weak_terms",
                               return_value=(["Northwind"], [("noise", 0, 40)])), \
                mock.patch.object(interests, "_call_json", side_effect=fake):
            interests.run_interest(self.conn, None, self.interest, self.budget,
                                   self.limiter, dry_run=True)
        left = [r[0] for r in self.conn.execute("SELECT term FROM interest_terms")]
        self.assertEqual(left, ["Northwind"],
                         "a dropped term must leave the cache, or it comes back")


class TestDedupeTerms(unittest.TestCase):
    def test_case_variants_collapse(self):
        # FTS matching is case-insensitive, so these are one query.
        self.assertEqual(interests.dedupe_terms(["Stelle", "stelle"]), ["Stelle"])

    def test_a_prefix_absorbs_its_own_stem(self):
        self.assertEqual(interests.dedupe_terms(["hiring", "hiring*"]), ["hiring*"])

    def test_distinct_terms_survive_in_order(self):
        self.assertEqual(interests.dedupe_terms(["Kaffee*", "espresso", "Barista"]),
                         ["Kaffee*", "espresso", "Barista"])

    def test_an_enumerated_family_collapses_to_its_prefix(self):
        # Measured twice on the live prompt: Asked for the prefix, the model
        # lists the members instead and spends nine slots matching less than one.
        self.assertEqual(
            interests.dedupe_terms(
                ["Kaffee", "Kaffeebohnen", "Kaffeehaus", "Kaffeemaschine", "Bohnen"]),
            ["Kaffee*", "Bohnen"])

    def test_a_longer_prefix_folds_into_a_shorter_one(self):
        self.assertEqual(interests.dedupe_terms(["Röst*", "Rösterei*"]), ["Röst*"])

    def test_a_short_stem_never_swallows_a_family(self):
        # `job*` would match every word beginning "job". The compounds are safer.
        self.assertEqual(interests.dedupe_terms(["job", "jobsuche"]),
                         ["job", "jobsuche"])

    def test_a_star_inside_a_word_moves_to_the_end(self):
        # `*` is only FTS5's prefix operator at the end of a term. Inside a
        # quoted one it is a literal asterisk, so `Gehalt*serhöhung` matched
        # nothing at all. The model writes the stem it had in mind mid-word.
        self.assertEqual(interests.dedupe_terms(["Gehalt*serhöhung"]),
                         ["Gehaltserhöhung*"])

    def test_repairing_a_star_can_expose_a_duplicate(self):
        self.assertEqual(
            interests.dedupe_terms(["Gehalts*verhandlung", "Gehaltsverhandlung*"]),
            ["Gehaltsverhandlung*"])


class TestTrimBroadTerms(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def test_drops_the_widest_term_until_it_fits(self):
        # "Northwind" matches 2 of the fixture rows, "Kaffee" 1. A ceiling of 1
        # can only be met by dropping the wider one.
        kept, dropped = interests.trim_broad_terms(
            self.conn, ["Northwind", "Kaffee"], 1)
        self.assertEqual(kept, ["Kaffee"])
        self.assertEqual([t for t, _ in dropped], ["Northwind"])

    def test_an_interest_that_fits_keeps_every_term(self):
        kept, dropped = interests.trim_broad_terms(
            self.conn, ["Northwind", "Kaffee"], 500)
        self.assertEqual(kept, ["Northwind", "Kaffee"])
        self.assertEqual(dropped, [])

    def test_never_trims_to_nothing(self):
        kept, _ = interests.trim_broad_terms(self.conn, ["Northwind"], 0)
        self.assertEqual(kept, ["Northwind"])


class TestTermStats(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)

    def _judge(self, msg_id: int, verdict: int):
        self.conn.execute(
            "INSERT INTO interest_hits (interest_id, msg_id, version, verdict) "
            "VALUES (?,?,?,?)",
            (self.interest["interest_id"], msg_id, self.interest["version"],
             verdict))

    def stats(self, terms):
        return {s[0]: s[1:] for s in interests.term_stats(
            self.conn, self.interest["interest_id"], self.interest["version"],
            terms)}

    def test_only_excludes_accepts_another_term_also_matches(self):
        # msg 1 has both "Northwind" and "contact". Msg 3 only "Northwind".
        # So "contact" carries nothing of its own, even at a 100% rate, which
        # is the whole reason `only` exists as a separate column.
        self._judge(1, 1)
        self._judge(3, 1)
        s = self.stats(["Northwind", "contact"])
        self.assertEqual(s["Northwind"], (2, 2, 1, 1))
        self.assertEqual(s["contact"], (1, 1, 0, 0))

    def test_cost_counts_the_judged_no_other_term_retrieved(self):
        # A rejected message only "contact" matched is what dropping "contact"
        # would SAVE, and it is invisible in `only`, which counts accepts.
        self._judge(1, 1)
        self._judge(2, 0)
        s = self.stats(["Northwind", "Kaffee"])
        self.assertEqual(s["Kaffee"], (1, 0, 0, 1))

    def test_rejects_count_as_judged_but_not_accepted(self):
        self._judge(1, 1)
        self._judge(3, 0)
        self.assertEqual(self.stats(["Northwind"])["Northwind"], (2, 1, 1, 2))

    def test_a_term_matching_nothing_judged_is_all_zeroes(self):
        self._judge(1, 1)
        self.assertEqual(self.stats(["Kaffee"])["Kaffee"], (0, 0, 0, 0))

    def test_verdicts_at_another_version_are_ignored(self):
        self._judge(1, 1)
        self.conn.execute(
            "INSERT INTO interest_hits (interest_id, msg_id, version, verdict) "
            "VALUES (?,?,?,1)", (self.interest["interest_id"], 3,
                                 self.interest["version"] + 1))
        self.assertEqual(self.stats(["Northwind"])["Northwind"], (1, 1, 1, 1))


class TestTrimWeakTerms(unittest.TestCase):
    """Dropping a term on what the corpus measured, not on what the prompt asked
    for. The prompt has asked twice and produced `AI` both times."""

    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.iid, self.ver = self.interest["interest_id"], self.interest["version"]
        self._next = 100

    def _corpus(self, text: str, n: int, verdict: int):
        for _ in range(n):
            self._next += 1
            self.conn.execute(
                "INSERT INTO messages (msg_id, chat_id, from_me, ts, text) "
                "VALUES (?, 'g1@g.us', 0, ?, ?)", (self._next, self._next, text))
            self.conn.execute(
                "INSERT INTO interest_hits "
                "(interest_id, msg_id, version, verdict) VALUES (?,?,?,?)",
                (self.iid, self._next, self.ver, verdict))

    def trim(self, terms):
        return interests.trim_weak_terms(self.conn, self.iid, self.ver, terms)

    def test_drops_a_term_that_only_ever_costs_judging(self):
        self._corpus("Northwind demo", 3, 1)
        self._corpus("some noise here", 30, 0)
        kept, dropped = self.trim(["Northwind", "noise"])
        self.assertEqual(kept, ["Northwind"])
        self.assertEqual([d[0] for d in dropped], ["noise"])

    def test_a_bad_rate_alone_is_not_enough(self):
        # 2 accepts in 30 is a terrible rate, but they are 2 accepts nothing else
        # catches: The case that makes a rate-only rule destroy recall.
        self._corpus("Northwind demo", 3, 1)
        self._corpus("some noise here", 28, 0)
        self._corpus("more noise here", 2, 1)
        self.assertEqual(self.trim(["Northwind", "noise"])[1], [])

    def test_a_term_below_the_trial_floor_is_left_alone(self):
        self._corpus("Northwind demo", 3, 1)
        self._corpus("some noise here", 10, 0)
        self.assertEqual(self.trim(["Northwind", "noise"])[1], [])

    def test_never_trims_to_nothing(self):
        self._corpus("some noise here", 30, 0)
        self.assertEqual(self.trim(["noise"]), (["noise"], []))

    def test_a_covered_term_is_exposed_once_its_cover_goes(self):
        # `beta` costs nothing while `alpha` retrieves everything it does, so a
        # single pass would keep it forever. Recomputing after each drop is what
        # separates AI/KI/LLM, which cover each other, from a term that earns it.
        self._corpus("Northwind demo", 3, 1)
        self._corpus("alpha beta junk", 25, 0)
        self._corpus("alpha only junk", 25, 0)
        kept, dropped = self.trim(["Northwind", "alpha", "beta"])
        self.assertEqual(kept, ["Northwind"])
        self.assertEqual([d[0] for d in dropped], ["alpha", "beta"])


class TestScore(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.iid = self.interest["interest_id"]

    def _judge(self, msg_id: int, verdict: int, version: int = 1):
        self.conn.execute(
            "INSERT INTO interest_hits (interest_id, msg_id, version, verdict) "
            "VALUES (?,?,?,?)", (self.iid, msg_id, version, verdict))

    def _label(self, msg_id: int, label: int):
        self.conn.execute(
            "INSERT INTO interest_feedback (interest_id, msg_id, label) "
            "VALUES (?,?,?)", (self.iid, msg_id, label))

    def test_confusion_matrix(self):
        self._judge(1, 1); self._label(1, 1)   # accepted, wanted     -> tp
        self._judge(2, 1); self._label(2, 0)   # accepted, unwanted   -> fp
        self._judge(3, 0); self._label(3, 1)   # rejected, wanted     -> fn
        self._judge(4, 0); self._label(4, 0)   # rejected, unwanted   -> tn
        self.assertEqual(interests.score(self.conn, self.iid, 1), (1, 1, 1, 1))

    def test_unlabelled_verdicts_are_not_scored(self):
        self._judge(1, 1)
        self._judge(2, 1); self._label(2, 0)
        self.assertEqual(interests.score(self.conn, self.iid, 1), (0, 1, 0, 0))

    def test_a_label_survives_a_version_bump(self):
        # The whole reason interest_feedback is unversioned: A prose edit
        # re-judges everything, and the labels have to still be there to say
        # whether the re-judge was an improvement.
        self._label(1, 1)
        self._judge(1, 0, version=1)
        self.assertEqual(interests.score(self.conn, self.iid, 1), (0, 0, 1, 0))
        self._judge(1, 1, version=2)
        self.assertEqual(interests.score(self.conn, self.iid, 2), (1, 0, 0, 0))

    def test_no_labels_scores_empty(self):
        self._judge(1, 1)
        self.assertEqual(interests.score(self.conn, self.iid, 1), (0, 0, 0, 0))


class TestReJudgeDropsVerdicts(unittest.TestCase):
    """`--re-judge` clears verdicts per interest, never for the whole run: The
    budget is shared, so an up-front bulk delete leaves whatever the run cannot
    reach with no verdicts at all."""

    def setUp(self):
        self.conn = make_db()
        self.interest = add_interest(self.conn)
        self.conn.execute(
            "INSERT INTO interest_hits (interest_id, msg_id, version, verdict) "
            "VALUES (?, 1, 1, 1)", (self.interest["interest_id"],))
        self.conn.commit()

    def _n_hits(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM interest_hits").fetchone()[0]

    def test_drops_when_the_budget_still_has_room(self):
        budget = interests.RunBudget(900, 0)
        self.assertTrue(
            interests._drop_verdicts(self.conn, self.interest, budget))
        self.assertEqual(self._n_hits(), 0)

    def test_an_exhausted_budget_keeps_them(self):
        budget = interests.RunBudget(0, 0)
        self.assertFalse(
            interests._drop_verdicts(self.conn, self.interest, budget))
        self.assertEqual(self._n_hits(), 1)


class TestNamelessMigration(unittest.TestCase):
    """migrate._nameless_interests: Label goes nullable, and the titles the
    retired truncation fallback wrote are cleared so the server re-names them.

    The old DDL is spelled out here rather than taken from db/schema.sql, which
    now ships the relaxed one: The point of the test is the upgrade path off a
    DB that still has NOT NULL."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE interests (
              interest_id  INTEGER PRIMARY KEY,
              label        TEXT NOT NULL,
              description  TEXT,
              source       TEXT NOT NULL DEFAULT 'user',
              subscribed   INTEGER NOT NULL DEFAULT 0,
              version      INTEGER NOT NULL DEFAULT 1,
              dismissed_at TEXT,
              expand_failed_version INTEGER,
              created_at   TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE interest_hits (
              interest_id INTEGER NOT NULL
                REFERENCES interests(interest_id) ON DELETE CASCADE,
              msg_id INTEGER NOT NULL, verdict INTEGER
            );""")

    def add(self, label: str, description: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO interests (label, description) VALUES (?, ?)",
            (label, description))
        return cur.lastrowid

    def label_of(self, iid: int):
        return self.conn.execute(
            "SELECT label FROM interests WHERE interest_id = ?", (iid,)).fetchone()[0]

    def test_an_ellipsis_over_its_own_prose_is_cleared(self):
        iid = self.add("Anything about SpaceX: Launches, Starship…",
                       "Anything about SpaceX: Launches, Starship, Starlink.")
        migrate._nameless_interests(self.conn)
        self.assertIsNone(self.label_of(iid))

    def test_a_short_description_used_whole_is_cleared(self):
        iid = self.add("Coffee gear and roasters", "Coffee gear and roasters.")
        migrate._nameless_interests(self.conn)
        self.assertIsNone(self.label_of(iid))

    def test_a_real_name_survives(self):
        iid = self.add("SpaceX", "Anything about SpaceX: Launches, Starship.")
        migrate._nameless_interests(self.conn)
        self.assertEqual(self.label_of(iid), "SpaceX")

    def test_a_name_that_merely_starts_the_sentence_survives(self):
        # "Coffee" opens its own description. Only a title that IS the whole
        # sentence, or an ellipsis over it, is the fallback showing through.
        iid = self.add("Coffee", "Coffee gear, roasters, beans and cafés.")
        migrate._nameless_interests(self.conn)
        self.assertEqual(self.label_of(iid), "Coffee")

    def test_the_column_accepts_null_afterwards(self):
        migrate._nameless_interests(self.conn)
        self.conn.execute(
            "INSERT INTO interests (label, description) VALUES (NULL, 'x')")

    def test_the_rebuild_keeps_the_verdicts_hanging_off_it(self):
        """The rebuild DROPs `interests`, and every cached verdict is an ON
        DELETE CASCADE child of it. Getting foreign_keys wrong here silently
        deletes the one thing in this feature that costs real money."""
        iid = self.add("SpaceX", "Launches.")
        self.conn.execute(
            "INSERT INTO interest_hits VALUES (?, 1, 1)", (iid,))
        migrate._nameless_interests(self.conn)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM interest_hits").fetchone()[0], 1)

    def test_rename_forgets_a_title_without_touching_its_version(self):
        """The gap `_name_unnamed` does not cover: It only fires on a MISSING
        name, and a name written under an older prompt is present. Rewording the
        prose would re-derive it and throw away every cached verdict, so the
        repair has to be this cheap one: NULL it, let the next read derive."""
        migrate._nameless_interests(self.conn)
        iid = self.add("SpaceX launches Starship Starlink", "Anything about SpaceX.")
        interests.cmd_rename(self.conn, only=iid)
        label, version = self.conn.execute(
            "SELECT label, version FROM interests WHERE interest_id = ?",
            (iid,)).fetchone()
        self.assertIsNone(label)
        self.assertEqual(version, 1)

    def test_rename_leaves_a_dismissed_name_alone(self):
        """A dismissed interest's label is a tombstone suggest_interests matches
        candidates against, and `_name_unnamed` skips dismissed rows, so
        clearing one here would clear it for good, and tonight's clustering
        would offer that subject straight back."""
        migrate._nameless_interests(self.conn)
        iid = self.add("Parking", "Finding a parking spot.")
        self.conn.execute(
            "UPDATE interests SET dismissed_at = '2026-08-01' WHERE interest_id = ?",
            (iid,))
        interests.cmd_rename(self.conn, only=None)
        self.assertEqual(self.label_of(iid), "Parking")

    def test_rename_dry_run_writes_nothing(self):
        migrate._nameless_interests(self.conn)
        iid = self.add("SpaceX launches Starship", "Anything about SpaceX.")
        interests.cmd_rename(self.conn, only=iid, dry_run=True)
        self.assertEqual(self.label_of(iid), "SpaceX launches Starship")

    def test_it_is_idempotent(self):
        self.assertEqual(migrate._nameless_interests(self.conn), 0)
        self.add("SpaceX", "Launches.")
        migrate._nameless_interests(self.conn)
        self.assertEqual(migrate._nameless_interests(self.conn), 0)


if __name__ == "__main__":
    unittest.main()

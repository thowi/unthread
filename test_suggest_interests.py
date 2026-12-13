#!/usr/bin/env python3
"""Tests for suggest_interests.py: Cluster labels becoming candidate interests.

No API calls: `interests._call_json` is the seam every LLM call goes through, so
patching it exercises the real caching, the real replace semantics and the real
handling of a failed call.

    uv run pytest test_suggest_interests.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest
from unittest import mock

import suggest_interests as si

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")


def make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def add_topics(conn, *labels_and_summaries) -> None:
    conn.executemany(
        "INSERT INTO topics (chat_id, label, summary, method) VALUES (NULL,?,?,?)",
        [(lbl, summary, si.METHOD) for lbl, summary in labels_and_summaries])
    conn.commit()


def autos(conn) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT label, COALESCE(description,'') FROM interests "
        "WHERE source='auto' AND subscribed=0 AND dismissed_at IS NULL "
        "ORDER BY label")]


def keep_all(n: int) -> list[dict]:
    return [{"i": i, "keep": True, "same_as": -1, "why": "ok"} for i in range(n)]


class TestCandidates(unittest.TestCase):
    def test_unlabeled_clusters_are_skipped(self):
        conn = make_db()
        add_topics(conn, ("Coffee", "beans and cafes"), (None, "no label"))
        conn.execute("INSERT INTO topics (chat_id, label, summary, method) "
                     "VALUES (NULL, '  ', 'blank', ?)", (si.METHOD,))
        conn.commit()
        self.assertEqual([c["label"] for c in si.cluster_candidates(conn)], ["Coffee"])

    def test_other_clustering_methods_are_ignored(self):
        conn = make_db()
        add_topics(conn, ("Coffee", "beans"))
        conn.execute("INSERT INTO topics (chat_id, label, summary, method) "
                     "VALUES (NULL, 'Legacy', 'old', 'minibatch_kmeans')")
        conn.commit()
        self.assertEqual([c["label"] for c in si.cluster_candidates(conn)], ["Coffee"])

    def test_reader_entries_cover_tracked_and_rejected(self):
        conn = make_db()
        conn.execute("INSERT INTO interests (label, description, subscribed) "
                     "VALUES ('Coffee','beans',1)")
        conn.execute("INSERT INTO interests (label, description, subscribed, "
                     "dismissed_at) VALUES ('Banter','jokes',0,'2026-01-01')")
        conn.execute("INSERT INTO interests (label, source, subscribed) "
                     "VALUES ('Untouched','auto',0)")
        conn.commit()
        got = {e["label"]: e["state"] for e in si.reader_entries(conn)}
        self.assertEqual(got, {"Coffee": "tracked", "Banter": "rejected"})

    def test_an_unnamed_entry_falls_back_to_its_description(self):
        """`label` is nullable, and briefly NULL after `interests.py --rename`
        until the app re-derives it. A nightly run landing in that window used to
        crash on `None.lower()` in drop_known. Dropping the row instead would
        silently retract a tombstone."""
        conn = make_db()
        conn.execute("INSERT INTO interests (label, description, subscribed) "
                     "VALUES (NULL,'coffee gear and roasters',1)")
        conn.commit()
        entries = si.reader_entries(conn)
        self.assertEqual([e["label"] for e in entries],
                         ["coffee gear and roasters"])
        self.assertEqual(
            si.drop_known([{"label": "Coffee gear and roasters", "summary": "x"}],
                          entries), [])


class TestTriage(unittest.TestCase):
    def test_drops_what_the_model_rejects(self):
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"},
                 {"label": "Banter", "summary": "b"}]
        results = [{"i": 0, "keep": True, "same_as": -1, "why": "specific"},
                   {"i": 1, "keep": False, "same_as": -1, "why": "a way of talking"}]
        with mock.patch.object(si, "_call_json", return_value=results):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual([c["label"] for c in kept], ["Coffee"])

    def test_a_candidate_the_reader_already_tracks_never_reaches_the_model(self):
        """Live: The tier offered "AI in Software Development" while an interest of
        that exact name sat subscribed in the list above it."""
        conn = make_db()
        cands = [{"label": "AI in Software Development", "summary": "a"},
                 {"label": "Coffee", "summary": "b"}]
        existing = [{"label": "ai in software development", "description": "x",
                     "state": "tracked"}]
        with mock.patch.object(si, "_call_json", return_value=keep_all(1)) as call:
            kept = si.triage(conn, None, cands, existing)
        self.assertEqual([c["label"] for c in kept], ["Coffee"])
        self.assertNotIn("AI in Software Development", call.call_args.args[1])

    def test_a_dismissed_name_is_a_tombstone_the_model_cannot_override(self):
        conn = make_db()
        cands = [{"label": "Banter", "summary": "a"}]
        existing = [{"label": "Banter", "description": "", "state": "rejected"}]
        with mock.patch.object(si, "_call_json") as call:
            self.assertEqual(si.triage(conn, None, cands, existing), [])
        call.assert_not_called()

    def test_the_survivor_carries_the_rewritten_description(self):
        """The cluster summary describes a cluster and excludes nothing. What a
        suggestion ships with has to be prose the judge can act on."""
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "Discussions revolve around beans"}]
        results = [{"i": 0, "description": "Beans and gear. Not: coffee invites.",
                    "keep": True, "same_as": -1, "why": "specific"}]
        with mock.patch.object(si, "_call_json", return_value=results):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual(kept[0]["description"], "Beans and gear. Not: coffee invites.")

    def test_a_missing_rewrite_falls_back_to_the_cluster_summary(self):
        """Also the path for triages cached before the field existed."""
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "beans"}]
        with mock.patch.object(si, "_call_json", return_value=keep_all(1)):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual(kept[0]["description"], "beans")

    def test_second_run_uses_the_cache(self):
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"}]
        with mock.patch.object(si, "_call_json", return_value=keep_all(1)) as call:
            si.triage(conn, None, cands, [])
            si.triage(conn, None, cands, [])
        self.assertEqual(call.call_count, 1)

    def test_refresh_bypasses_the_cache(self):
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"}]
        with mock.patch.object(si, "_call_json", return_value=keep_all(1)) as call:
            si.triage(conn, None, cands, [])
            si.triage(conn, None, cands, [], refresh=True)
        self.assertEqual(call.call_count, 2)

    def test_changed_reader_entries_are_a_different_cache_key(self):
        """Subscribing to something must re-triage: It is a new dedup target.

        The entry deliberately does not share the candidate's name: An identical
        name is dropped without a call at all (see drop_known)."""
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"}]
        with mock.patch.object(si, "_call_json", return_value=keep_all(1)) as call:
            si.triage(conn, None, cands, [])
            si.triage(conn, None, cands,
                      [{"label": "Espresso gear", "description": "x",
                        "state": "tracked"}])
        self.assertEqual(call.call_count, 2)

    def test_a_failed_call_returns_none_not_an_empty_list(self):
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"}]
        with mock.patch.object(si, "_call_json", return_value=None):
            self.assertIsNone(si.triage(conn, None, cands, []))

    def test_an_unanswered_candidate_survives(self):
        """Silence must not delete a suggestion: See the comment in resolve()."""
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"},
                 {"label": "Apartments", "summary": "b"}]
        answered = [{"i": 0, "keep": True, "same_as": -1, "why": "ok"}]
        with mock.patch.object(si, "_call_json", return_value=answered):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual([c["label"] for c in kept], ["Coffee", "Apartments"])

    def test_out_of_range_and_duplicate_indices_are_ignored(self):
        conn = make_db()
        cands = [{"label": "Coffee", "summary": "a"}]
        results = [{"i": 0, "keep": False, "same_as": -1, "why": "no"},
                   {"i": 0, "keep": True, "same_as": -1, "why": "contradiction"},
                   {"i": 9, "keep": True, "same_as": -1, "why": "nonexistent"}]
        with mock.patch.object(si, "_call_json", return_value=results):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual(kept, [])


class TestResolveDuplicateGroups(unittest.TestCase):
    """The mutual-deferral repair. Observed live: All three "Social gatherings"
    candidates were dropped, each naming another, and the subject vanished."""

    def test_a_group_that_dropped_everyone_is_revived_once(self):
        results = [{"i": 0, "keep": False, "same_as": 1, "why": "dupe"},
                   {"i": 1, "keep": False, "same_as": 2, "why": "dupe"},
                   {"i": 2, "keep": False, "same_as": 0, "why": "dupe"}]
        self.assertEqual(si.resolve(results, 3), [0])

    def test_a_group_with_a_survivor_is_left_alone(self):
        results = [{"i": 0, "keep": True, "same_as": -1, "why": "clearest"},
                   {"i": 1, "keep": False, "same_as": 0, "why": "dupe"},
                   {"i": 2, "keep": False, "same_as": 0, "why": "dupe"}]
        self.assertEqual(si.resolve(results, 3), [0])

    def test_a_chain_into_a_survivor_is_left_alone(self):
        results = [{"i": 0, "keep": True, "same_as": -1, "why": "clearest"},
                   {"i": 1, "keep": False, "same_as": 0, "why": "dupe"},
                   {"i": 2, "keep": False, "same_as": 1, "why": "dupe of a dupe"}]
        self.assertEqual(si.resolve(results, 3), [0])

    def test_deferring_to_something_dropped_on_its_merits_revives(self):
        """Not a cycle: 1 points at 0, which was dropped for being junk."""
        results = [{"i": 0, "keep": False, "same_as": -1, "why": "a way of talking"},
                   {"i": 1, "keep": False, "same_as": 0, "why": "dupe"}]
        self.assertEqual(si.resolve(results, 2), [1])

    def test_a_lone_drop_on_its_merits_stays_dropped(self):
        results = [{"i": 0, "keep": False, "same_as": -1, "why": "too broad"}]
        self.assertEqual(si.resolve(results, 1), [])

    def test_self_reference_is_treated_as_no_target(self):
        results = [{"i": 0, "keep": False, "same_as": 0, "why": "confused"}]
        self.assertEqual(si.resolve(results, 1), [])


class TestCap(unittest.TestCase):
    def test_survivors_are_truncated_to_the_ceiling(self):
        """The prompt asks for a ceiling. The model ignored it live (19 for 15)."""
        conn = make_db()
        n = si.INTEREST_MAX_SUGGESTIONS + 4
        cands = [{"label": f"C{i}", "summary": "x"} for i in range(n)]
        with mock.patch.object(si, "_call_json", return_value=keep_all(n)):
            kept = si.triage(conn, None, cands, [])
        self.assertEqual(len(kept), si.INTEREST_MAX_SUGGESTIONS)
        self.assertEqual(kept[0]["label"], "C0")

    def test_candidates_arrive_biggest_cluster_first(self):
        conn = make_db()
        add_topics(conn, ("Small", "s"), ("Big", "b"))
        ids = [r[0] for r in conn.execute(
            "SELECT topic_id FROM topics ORDER BY topic_id")]
        conn.execute("INSERT INTO threads (thread_id, chat_id) VALUES (1, NULL)")
        conn.execute("INSERT INTO threads (thread_id, chat_id) VALUES (2, NULL)")
        conn.executemany(
            "INSERT INTO thread_topics (thread_id, topic_id, score) VALUES (?,?,0)",
            [(1, ids[0]), (1, ids[1]), (2, ids[1])])
        conn.commit()
        self.assertEqual([c["label"] for c in si.cluster_candidates(conn)],
                         ["Big", "Small"])


class TestReplace(unittest.TestCase):
    def test_writes_the_kept_candidates(self):
        conn = make_db()
        added, removed = si.replace_suggestions(
            conn, [{"label": "Coffee", "description": "beans"}])
        self.assertEqual((added, removed), (1, 0))
        self.assertEqual(autos(conn), [("Coffee", "beans")])

    def test_unchanged_input_is_a_no_op(self):
        """Nightly re-clustering must not churn ids and cascade preview verdicts."""
        conn = make_db()
        kept = [{"label": "Coffee", "description": "beans"}]
        si.replace_suggestions(conn, kept)
        iid = conn.execute("SELECT interest_id FROM interests").fetchone()[0]
        self.assertEqual(si.replace_suggestions(conn, kept), (0, 0))
        self.assertEqual(
            conn.execute("SELECT interest_id FROM interests").fetchone()[0], iid)

    def test_subscribed_auto_rows_survive(self):
        conn = make_db()
        conn.execute("INSERT INTO interests (label, description, source, subscribed) "
                     "VALUES ('Mine','promoted','auto',1)")
        conn.commit()
        si.replace_suggestions(conn, [{"label": "Coffee", "description": "beans"}])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interests WHERE subscribed=1")
            .fetchone()[0], 1)

    def test_dismissed_rows_survive_as_tombstones(self):
        conn = make_db()
        conn.execute("INSERT INTO interests (label, source, subscribed, dismissed_at) "
                     "VALUES ('Banter','auto',0,'2026-01-01')")
        conn.commit()
        si.replace_suggestions(conn, [{"label": "Coffee", "description": "beans"}])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interests WHERE dismissed_at "
                         "IS NOT NULL").fetchone()[0], 1)

    def test_user_authored_interests_are_untouched(self):
        conn = make_db()
        conn.execute("INSERT INTO interests (label, source, subscribed) "
                     "VALUES ('Hand written','user',0)")
        conn.commit()
        si.replace_suggestions(conn, [{"label": "Coffee", "description": "beans"}])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interests WHERE source='user'")
            .fetchone()[0], 1)

    def test_dropping_a_suggestion_clears_its_cached_verdicts(self):
        conn = make_db()
        si.replace_suggestions(conn, [{"label": "Coffee", "description": "beans"}])
        iid = conn.execute("SELECT interest_id FROM interests").fetchone()[0]
        conn.execute("INSERT INTO chats (chat_id) VALUES ('g1@g.us')")
        conn.execute("INSERT INTO messages (msg_id, chat_id, from_me, ts, text) "
                     "VALUES (1,'g1@g.us',0,1,'x')")
        conn.execute("INSERT INTO interest_terms (interest_id, version, term) "
                     "VALUES (?,1,'kaffee')", (iid,))
        conn.execute("INSERT INTO interest_hits (interest_id, msg_id, version, "
                     "verdict) VALUES (?,1,1,1)", (iid,))
        conn.commit()
        si.replace_suggestions(conn, [{"label": "Apartments", "description": "flats"}])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interest_hits").fetchone()[0], 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interest_terms").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

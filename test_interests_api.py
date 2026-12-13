#!/usr/bin/env python3
"""The Interests read/write API (server.py).

Covers the two behaviours that are easy to get wrong and invisible when they
are: Consecutive matches collapsing into ONE card (design §3), and a prose edit
bumping `version`, which invalidates every verdict but must NOT touch the
reader's labels (decision 13).

    uv run --with pytest pytest test_interests_api.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import chat_stats
import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy


def reset_db():
    conn = sqlite3.connect(DB)
    for t in ("interest_feedback", "interest_hits", "interest_terms",
              "interests", "message_triage", "messages", "threads", "chats"):
        conn.execute(f"DELETE FROM {t}")
    conn.executemany("INSERT INTO chats (chat_id, name) VALUES (?,?)",
                     [("g1@g.us", "Team"), ("g2@g.us", "Other")])
    conn.commit()
    return conn


def add_messages(conn, rows, chat_id="g1@g.us"):
    """rows: (msg_id, ts, text)."""
    conn.executemany(
        "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
        "content_hash) VALUES (?, ?, 0, ?, ?, 0, ?)",
        [(m, chat_id, ts, text, f"h{hash(text)}") for m, ts, text in rows])
    conn.commit()


def add_thread(conn, thread_id, msg_ids, chat_id="g1@g.us"):
    conn.execute("INSERT OR IGNORE INTO threads (thread_id, chat_id) VALUES (?,?)",
                 (thread_id, chat_id))
    conn.executemany("UPDATE messages SET thread_id = ? WHERE msg_id = ?",
                     [(thread_id, m) for m in msg_ids])
    conn.commit()


def add_interest(conn, label="Coffee", desc="coffee gear and roasters"):
    cur = conn.execute(
        "INSERT INTO interests (label, description, subscribed) VALUES (?,?,1)",
        (label, desc))
    conn.commit()
    return cur.lastrowid


def expand(conn, iid, terms, version=1):
    """Cache an interest's search terms, i.e. mark that a pass has run for it."""
    conn.executemany(
        "INSERT INTO interest_terms (interest_id, version, term) VALUES (?,?,?)",
        [(iid, version, t) for t in terms])
    conn.commit()


def judge(conn, iid, msg_ids, verdict=1, version=1, reason="looks right"):
    conn.executemany(
        "INSERT INTO interest_hits (interest_id, msg_id, version, verdict, reason) "
        "VALUES (?,?,?,?,?)",
        [(iid, m, version, verdict, reason) for m in msg_ids])
    conn.commit()


class InterestsApiTest(unittest.TestCase):
    def setUp(self):
        self.conn = reset_db()
        self.addCleanup(self.conn.close)
        # A naming pass whose loop closed before it ran leaves the flag set, and
        # every later test would then skip naming entirely.
        server._naming = False
        self.title(None)
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def title(self, value):
        """Stand in for the model that names an interest.

        Stubbed for EVERY test, not only the ones about naming: Creating or
        rewording an interest always names it now, so a test that merely posts
        one would otherwise make a paid call on any machine with a key."""
        real = server._title_sync
        server._title_sync = lambda _description: value
        self.addCleanup(setattr, server, "_title_sync", real)


class TestList(InterestsApiTest):
    def test_counts_accepted_hits_only(self):
        add_messages(self.conn, [(1, 1000, "great espresso"),
                                 (2, 2000, "terrible coffee"),
                                 (3, 3000, "unrelated")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2], verdict=1)
        judge(self.conn, iid, [3], verdict=0)
        r = self.client.get("/api/interests")
        self.assertEqual(r.status_code, 200)
        card = r.json()["interests"][0]
        self.assertEqual(card["n_hits"], 2)
        self.assertEqual(card["last_ts"], 2000)

    def test_archived_hits_are_hidden_until_asked_for(self):
        add_messages(self.conn, [(1, 1000, "great espresso"),
                                 (2, 2000, "more coffee")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        self.conn.execute(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (1, 123)")
        self.conn.commit()
        self.assertEqual(
            self.client.get("/api/interests").json()["interests"][0]["n_hits"], 1)
        self.assertEqual(
            self.client.get("/api/interests?archived=true")
                .json()["interests"][0]["n_hits"], 2)

    def test_verdicts_at_an_old_version_do_not_count(self):
        add_messages(self.conn, [(1, 1000, "great espresso")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1], version=99)
        self.assertEqual(
            self.client.get("/api/interests").json()["interests"][0]["n_hits"], 0)


class TestListOrder(InterestsApiTest):
    """Newest content first. The list used to rank on hit count, which sorted by
    how broad a query was rather than by whether anything had happened in it."""

    def labels(self):
        return [c["label"]
                for c in self.client.get("/api/interests").json()["interests"]]

    def test_the_interest_with_the_newest_hit_leads(self):
        add_messages(self.conn, [(1, 1000, "a"), (2, 2000, "b"), (3, 9000, "c")])
        big = add_interest(self.conn, label="Big")
        recent = add_interest(self.conn, label="Recent")
        judge(self.conn, big, [1, 2])
        judge(self.conn, recent, [3])
        self.assertEqual(self.labels(), ["Recent", "Big"])

    def test_an_interest_with_nothing_sorts_last(self):
        # MAX(ts) is NULL with no hits, and a silent interest belongs at the
        # bottom whatever SQLite's NULL ordering happens to be.
        add_messages(self.conn, [(1, 1000, "a")])
        add_interest(self.conn, label="Silent")
        loud = add_interest(self.conn, label="Loud")
        judge(self.conn, loud, [1])
        self.assertEqual(self.labels(), ["Loud", "Silent"])

    def test_an_archived_hit_does_not_hold_a_place_at_the_top(self):
        # The order reads the same filtered count the card shows, so dealing with
        # the newest hit demotes the interest instead of pinning it there.
        add_messages(self.conn, [(1, 1000, "a"), (2, 9000, "b")])
        older = add_interest(self.conn, label="Older")
        newer = add_interest(self.conn, label="Newer")
        judge(self.conn, older, [1])
        judge(self.conn, newer, [2])
        self.conn.execute(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (2, 123)")
        self.conn.commit()
        self.assertEqual(self.labels(), ["Older", "Newer"])


class TestInterestsBadge(InterestsApiTest):
    """The nav badge counts interests holding an unarchived hit: The same thing
    "waiting" means for Chats. It briefly counted UNSEEN hits against a watermark
    that merely opening the page moved."""

    def count(self):
        return self.client.get("/api/counts").json()["interests"]

    def test_an_interest_with_a_hit_counts(self):
        add_messages(self.conn, [(1, 1000, "great espresso")])
        judge(self.conn, add_interest(self.conn), [1])
        self.assertEqual(self.count(), 1)

    def test_reading_it_does_not_clear_it_but_archiving_does(self):
        add_messages(self.conn, [(1, 1000, "great espresso")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1])
        self.client.get(f"/api/interests/{iid}")
        self.assertEqual(self.count(), 1, "opening a feed is not dealing with it")
        r = self.client.post("/api/messages/archive", json={"msg_ids": [1]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.count(), 0)


class TestArchiveMessages(InterestsApiTest):
    """`e` on a hit card. Per-message, because most interest hits are in chats
    that never get threaded: The reach Interests exists for."""

    def setUp(self):
        super().setUp()
        add_messages(self.conn, [(1, 1000, "flat in Lisbon"),
                                 (2, 2000, "another flat")])
        self.iid = add_interest(self.conn)
        judge(self.conn, self.iid, [1, 2])

    def cards(self):
        return self.client.get(f"/api/interests/{self.iid}").json()["cards"]

    def test_archiving_a_hit_drops_it_from_the_feed(self):
        self.assertEqual(len(self.cards()), 2)
        self.client.post("/api/messages/archive", json={"msg_ids": [2]})
        self.assertEqual([c["match_ids"] for c in self.cards()], [[1]])

    def test_it_comes_back_on_undo(self):
        self.client.post("/api/messages/archive", json={"msg_ids": [2]})
        r = self.client.request(
            "DELETE", "/api/messages/archive", json={"msg_ids": [2]})
        self.assertEqual(r.json()["restored_count"], 1)
        self.assertEqual(len(self.cards()), 2)

    def test_it_leaves_the_rest_of_the_chat_alone(self):
        # The narrowest scope there is: Dismissing one card must not bury the
        # months of unrelated conversation around it.
        self.client.post("/api/messages/archive", json={"msg_ids": [2]})
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM message_triage "
                              "WHERE archived_at IS NOT NULL").fetchone()[0], 1)

    def test_archiving_nothing_is_a_400(self):
        self.assertEqual(
            self.client.post("/api/messages/archive",
                             json={"msg_ids": []}).status_code, 400)


class TestDetail(InterestsApiTest):
    def test_consecutive_matches_collapse_into_one_card(self):
        # Three matches seconds apart in one chat are one conversation to read.
        add_messages(self.conn, [(1, 1000, "anyone know a good roaster"),
                                 (2, 1010, "yes the one on Langstrasse"),
                                 (3, 1020, "their espresso is great")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2, 3])
        cards = self.client.get(f"/api/interests/{iid}").json()["cards"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(sorted(cards[0]["match_ids"]), [1, 2, 3])

    def test_matches_far_apart_are_separate_cards(self):
        add_messages(self.conn, [(1, 1000, "espresso"),
                                 (2, 999000, "coffee again")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        cards = self.client.get(f"/api/interests/{iid}").json()["cards"]
        self.assertEqual(len(cards), 2)

    def test_one_thread_is_one_card_however_far_apart_the_matches_are(self):
        # The reader's complaint: "the same thread appeared in another match, so
        # feeling redundant". A thread IS the unit of one conversation, so the
        # time window must not cut it up: 21% of matched threads were split.
        add_messages(self.conn, [(1, 1000, "espresso"),
                                 (2, 999000, "coffee again")])
        add_thread(self.conn, 7, [1, 2])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        cards = self.client.get(f"/api/interests/{iid}").json()["cards"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(sorted(cards[0]["match_ids"]), [1, 2])

    def test_a_thread_card_shows_the_matches_not_the_hours_between_them(self):
        # Merging on the thread must not widen the WINDOW to the outer bounds:
        # everything the chat said in between is a different conversation, and
        # on prod the worst card would have carried 657 messages.
        add_messages(self.conn, [(1, 1000, "espresso"),
                                 (2, 500000, "unrelated chatter"),
                                 (3, 999000, "coffee again")])
        add_thread(self.conn, 7, [1, 3])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 3])
        card = self.client.get(f"/api/interests/{iid}").json()["cards"][0]
        self.assertEqual([m["msg_id"] for m in card["messages"]], [1, 2, 3],
                         "2 rides along as a neighbour of both, and only once")

    def test_a_cross_posted_announcement_is_one_card(self):
        body = "We are hiring a barista, 60% role in Lisbon, start in August. " \
               "Send a CV if you know anyone who roasts."
        add_messages(self.conn, [(1, 1000, body)])
        add_messages(self.conn, [(2, 1000, body)], chat_id="g2@g.us")
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        cards = self.client.get(f"/api/interests/{iid}").json()["cards"]
        self.assertEqual(len(cards), 1)

    def test_a_short_line_repeating_is_not_a_cross_post(self):
        # "Sind am Spielplatz" recurs by coincidence, in different conversations.
        add_messages(self.conn, [(1, 1000, "Sind am Spielplatz")])
        add_messages(self.conn, [(2, 1000, "Sind am Spielplatz")],
                     chat_id="g2@g.us")
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        cards = self.client.get(f"/api/interests/{iid}").json()["cards"]
        self.assertEqual(len(cards), 2)

    def test_a_card_carries_context_around_the_match(self):
        # A bare "yes, still free" is unreadable. The neighbours are the point.
        add_messages(self.conn, [(1, 1000, "before two"), (2, 1100, "before one"),
                                 (3, 1200, "is the room still free"),
                                 (4, 1300, "after one"), (5, 1400, "after two")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [3])
        card = self.client.get(f"/api/interests/{iid}").json()["cards"][0]
        self.assertEqual(card["match_ids"], [3])
        self.assertEqual([m["msg_id"] for m in card["messages"]], [1, 2, 3, 4, 5])

    def test_context_stops_at_the_start_of_the_chat(self):
        add_messages(self.conn, [(1, 1000, "first message ever"),
                                 (2, 1100, "after one")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1])
        card = self.client.get(f"/api/interests/{iid}").json()["cards"][0]
        self.assertEqual([m["msg_id"] for m in card["messages"]], [1, 2])

    def test_unknown_interest_is_404(self):
        self.assertEqual(self.client.get("/api/interests/999").status_code, 404)


class TestArchivedCount(InterestsApiTest):
    """`n_archived` tells "found nothing" apart from "found it, you dealt with
    it": Decision 1's bounded cost, which on the real corpus hides two thirds
    of every accept and 39 of the employer interest's 41."""

    def setUp(self):
        super().setUp()
        add_messages(self.conn, [(1, 1000, "espresso"), (2, 999000, "roaster"),
                                 (3, 1999000, "beans")])
        self.iid = add_interest(self.conn)
        judge(self.conn, self.iid, [1, 2, 3])

    def archive(self, *msg_ids):
        self.conn.executemany(
            "INSERT INTO message_triage (msg_id, archived_at) VALUES (?, 123)",
            [(m,) for m in msg_ids])
        self.conn.commit()

    def get(self, archived=False):
        return self.client.get(
            f"/api/interests/{self.iid}" + ("?archived=true" if archived else "")
        ).json()

    def test_nothing_archived_reports_zero(self):
        self.assertEqual(self.get()["n_archived"], 0)

    def test_it_counts_what_the_feed_is_withholding(self):
        self.archive(1, 2)
        d = self.get()
        self.assertEqual(d["n_hits"], 1)
        self.assertEqual(d["n_archived"], 2)
        self.assertEqual(len(d["cards"]), 1)

    def test_an_entirely_archived_interest_still_reports_its_hits(self):
        # The case the empty state exists for: No cards, but three matches found.
        self.archive(1, 2, 3)
        d = self.get()
        self.assertEqual(d["cards"], [])
        self.assertEqual(d["n_hits"], 0)
        self.assertEqual(d["n_archived"], 3)

    def test_the_count_does_not_move_with_the_toggle(self):
        # It describes the triage state, not the current lens: The empty state
        # would otherwise claim nothing is archived the moment you look at them.
        self.archive(1, 2)
        self.assertEqual(self.get(archived=True)["n_archived"], 2)
        self.assertEqual(self.get(archived=True)["n_hits"], 3)

    def test_a_snoozed_hit_counts_as_archived(self):
        # Interests own no dismissal: Both marks hide a hit, so both belong here.
        self.conn.execute("INSERT INTO message_triage (msg_id, snoozed_until) "
                          "VALUES (1, strftime('%s','now') + 3600)")
        self.conn.commit()
        self.assertEqual(self.get()["n_archived"], 1)

    def test_rejects_are_not_counted(self):
        # 11,756 judged against 3,580 accepted: Counting verdicts rather than
        # accepts would report the whole retrieval as archived.
        add_messages(self.conn, [(4, 2999000, "unrelated")])
        judge(self.conn, self.iid, [4], verdict=0)
        self.archive(4)
        self.assertEqual(self.get()["n_archived"], 0)


class TestFeedback(InterestsApiTest):
    def setUp(self):
        super().setUp()
        add_messages(self.conn, [(1, 1000, "espresso")])
        self.iid = add_interest(self.conn)
        judge(self.conn, self.iid, [1])

    def rate(self, msg_ids, relevant, reason=None):
        return self.client.post(
            f"/api/interests/{self.iid}/feedback",
            json={"msg_ids": msg_ids, "relevant": relevant, "reason": reason})

    def card(self):
        return self.client.get(f"/api/interests/{self.iid}").json()["cards"][0]

    def test_a_reason_comes_back_on_the_card(self):
        self.rate([1], False, "'espresso martini' is about the bill")
        self.assertEqual(self.card()["feedback_reason"],
                         "'espresso martini' is about the bill")

    def test_a_reason_is_optional(self):
        # A label refused for want of a sentence is a label not given, and the
        # labels are what every quality change is gated on (decision 13).
        self.rate([1], False)
        self.assertIs(self.card()["relevant"], False)
        self.assertIsNone(self.card()["feedback_reason"])

    def test_remarking_does_not_leave_the_old_reason_behind(self):
        # The sentence explains THIS verdict, so a stale one is worse than none.
        self.rate([1], False, "wrong sense of the word")
        self.rate([1], True)
        self.assertIsNone(self.card()["feedback_reason"])

    def test_marking_not_relevant_shows_on_the_card(self):
        self.assertEqual(self.rate([1], False).status_code, 200)
        card = self.client.get(f"/api/interests/{self.iid}").json()["cards"][0]
        self.assertIs(card["relevant"], False)

    def test_remarking_replaces_rather_than_duplicates(self):
        self.rate([1], False)
        self.rate([1], True)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM interest_feedback")
                .fetchone()[0], 1)
        card = self.client.get(f"/api/interests/{self.iid}").json()["cards"][0]
        self.assertIs(card["relevant"], True)

    def test_clearing_feedback(self):
        self.rate([1], False)
        self.rate([1], None)
        card = self.client.get(f"/api/interests/{self.iid}").json()["cards"][0]
        self.assertIsNone(card["relevant"])

    def test_rating_a_card_labels_every_match_in_it(self):
        # The card is the unit the reader judges. Labelling only the first match
        # would leave the rest of a run silently unlabelled and quietly shrink
        # the gold set on the busiest conversations.
        add_messages(self.conn, [(2, 1010, "more espresso"),
                                 (3, 1020, "and again")])
        judge(self.conn, self.iid, [2, 3])
        card = self.client.get(f"/api/interests/{self.iid}").json()["cards"][0]
        self.assertEqual(len(card["match_ids"]), 3)
        self.rate(card["match_ids"], False)
        labelled = [r[0] for r in self.conn.execute(
            "SELECT msg_id FROM interest_feedback WHERE interest_id=? "
            "ORDER BY msg_id", (self.iid,))]
        self.assertEqual(labelled, [1, 2, 3])

    def test_an_empty_msg_id_list_is_rejected(self):
        self.assertEqual(self.rate([], False).status_code, 400)


class TestCrud(InterestsApiTest):
    def test_create_then_list(self):
        self.title("Cursor")
        r = self.client.post("/api/interests", json={"description": "the editor"})
        self.assertEqual(r.status_code, 200)
        iid = r.json()["interest_id"]
        labels = [c["label"] for c in
                  self.client.get("/api/interests").json()["interests"]]
        self.assertIn("Cursor", labels)
        self.assertEqual(r.json()["n_hits"], 0)
        self.assertEqual(
            self.conn.execute("SELECT version FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], 1)

    def test_the_model_names_the_interest(self):
        # One box. The reader describes what they want. Naming it is the
        # server's job, or they would write the same thought twice.
        self.title("Coffee gear")
        r = self.client.post("/api/interests",
                             json={"description": "Coffee gear and roasters."})
        self.assertEqual(r.json()["label"], "Coffee gear")

    def test_a_failed_naming_call_leaves_no_name_and_still_creates(self):
        """Naming is the one part of a create that can fail without the reader
        doing anything wrong, so it must not fail the create, and it must not
        invent a name either. This used to store the prose cut to 48 characters,
        which reads as half a sentence and makes the card suppress its own
        description as a duplicate ("SpaceX" -> "Anything about SpaceX:
        Launches, Starship…"). Absent is the honest state. _name_unnamed
        retries."""
        self.title(None)
        r = self.client.post("/api/interests", json={
            "description": "Flats or rooms actually being offered or sublet in "
                           "Lisbon, not general chat about housing."})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["label"])

    def test_reading_the_list_retries_a_name_that_failed(self):
        """The self-healing half. Naming can fail, there is no box to type one
        into, so something has to try again, and the list is where a missing
        name shows. Not awaited: The first response still carries the un-named
        card, and the reader sees the name on the next one."""
        self.title(None)
        iid = self.client.post("/api/interests",
                               json={"description": "coffee gear"}).json()["interest_id"]
        self.title("Coffee gear")
        self.assertIsNone(
            self.client.get("/api/interests").json()["interests"][0]["label"])
        for _ in range(20):   # the background task gets its turn on a later poll
            if self.client.get("/api/interests").json()["interests"][0]["label"]:
                break
        self.assertEqual(self.conn.execute(
            "SELECT label FROM interests WHERE interest_id = ?",
            (iid,)).fetchone()[0], "Coffee gear")

    def test_naming_wakes_the_open_list_exactly_once(self):
        """The names land after the response that triggered them, so the open
        list has no reason to ask again: It sat on un-named cards until a
        manual reload. It gets woken instead.

        And only while there is work: The refetch that wake causes must find
        nothing left to name and publish nothing, or the two spin forever."""
        published: list[dict] = []
        real = server.app.state.events.publish
        server.app.state.events.publish = published.append
        self.addCleanup(setattr, server.app.state.events, "publish", real)
        # The first pass wakes the list too, when it ends. Only the naming
        # counts here.
        async def no_pass(_interest_id: int, limit: int = 0) -> None:
            pass
        real_kick = server._kick_pass
        server._kick_pass = no_pass
        self.addCleanup(setattr, server, "_kick_pass", real_kick)

        self.title(None)
        self.client.post("/api/interests", json={"description": "coffee gear"})
        self.title("Coffee gear")
        for _ in range(20):
            self.client.get("/api/interests")
            if published:
                break
        self.assertEqual(published, [{"type": "interest"}])
        for _ in range(3):
            self.client.get("/api/interests")
        self.assertEqual(published, [{"type": "interest"}])

    def test_a_name_cannot_be_sent(self):
        # One box (decision 28). A client that sends a label must not get it:
        # the title always describes the prose, so the two cannot disagree.
        self.title("Coffee gear")
        r = self.client.post("/api/interests",
                             json={"label": "Espresso", "description": "coffee"})
        self.assertEqual(r.json()["label"], "Coffee gear")

    def test_rewording_renames_it(self):
        self.title(None)
        iid = add_interest(self.conn, label="Coffee", desc="coffee")
        self.title("Espresso gear")
        self.client.patch(f"/api/interests/{iid}",
                          json={"description": "espresso machines and grinders"})
        self.assertEqual(
            self.conn.execute("SELECT label FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], "Espresso gear")

    def test_an_edit_that_changes_nothing_keeps_the_name(self):
        # The regression this exists for: PATCH re-derived the label every time,
        # so re-saving unchanged prose replaced "SpaceX" with the first 48
        # characters of its own description.
        self.title(None)
        iid = add_interest(self.conn, label="SpaceX",
                           desc="Anything about SpaceX: Launches, Starship, Starlink.")
        self.client.patch(
            f"/api/interests/{iid}",
            json={"description": "Anything about SpaceX: Launches, Starship, Starlink."})
        self.assertEqual(
            self.conn.execute("SELECT label FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], "SpaceX")

    def test_an_interest_needs_prose_to_judge_against(self):
        self.assertEqual(
            self.client.post("/api/interests", json={"label": "Coffee"}).status_code,
            422)

    def test_editing_cannot_subscribe(self):
        # There are two ways to subscribe otherwise, and this one bumps `version`
        # whenever the prose differs by a space, discarding every cached verdict.
        iid = add_interest(self.conn, desc="coffee")
        self.conn.execute("UPDATE interests SET subscribed = 0 WHERE interest_id = ?",
                          (iid,))
        self.conn.commit()
        r = self.client.patch(f"/api/interests/{iid}",
                              json={"description": "coffee", "subscribed": True})
        self.assertFalse(r.json()["subscribed"])
        self.assertEqual(
            self.conn.execute("SELECT subscribed FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], 0)

    def test_rewording_bumps_the_version(self):
        iid = add_interest(self.conn, desc="coffee")
        self.client.patch(f"/api/interests/{iid}",
                          json={"label": "Coffee", "description": "espresso gear"})
        self.assertEqual(
            self.conn.execute("SELECT version FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], 2)

    def test_renaming_alone_does_not_bump_the_version(self):
        # The description is what the judge reads, so only it invalidates
        # verdicts. Re-judging the whole corpus over a typo in the title would
        # cost real money for no change in the answer.
        iid = add_interest(self.conn, desc="coffee")
        self.client.patch(f"/api/interests/{iid}",
                          json={"label": "Coffee & tea", "description": "coffee"})
        self.assertEqual(
            self.conn.execute("SELECT version FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], 1)

    def test_a_rewording_keeps_the_labels_but_drops_the_verdicts(self):
        # The point of decision 13: The gold set has to outlive the change it
        # exists to measure.
        add_messages(self.conn, [(1, 1000, "espresso")])
        iid = add_interest(self.conn, desc="coffee")
        judge(self.conn, iid, [1])
        self.client.post(f"/api/interests/{iid}/feedback",
                         json={"msg_ids": [1], "relevant": True})
        self.client.patch(f"/api/interests/{iid}",
                          json={"label": "Coffee", "description": "espresso gear"})
        self.assertEqual(
            self.client.get(f"/api/interests/{iid}").json()["n_hits"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM interest_feedback "
                              "WHERE interest_id=?", (iid,)).fetchone()[0], 1)

    def test_delete_cascades_to_terms_verdicts_and_labels(self):
        add_messages(self.conn, [(1, 1000, "espresso")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1])
        self.conn.execute("INSERT INTO interest_terms (interest_id, version, term) "
                          "VALUES (?,1,'espresso')", (iid,))
        self.conn.commit()
        self.client.post(f"/api/interests/{iid}/feedback",
                         json={"msg_ids": [1], "relevant": True})
        self.assertEqual(self.client.delete(f"/api/interests/{iid}").status_code, 200)
        for t in ("interest_hits", "interest_terms", "interest_feedback"):
            self.assertEqual(
                self.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE interest_id=?",
                                  (iid,)).fetchone()[0], 0, t)


class TestTermsDebug(InterestsApiTest):
    def test_only_counts_accepts_no_other_term_catches(self):
        # msg 1 matches both terms, msg 2 only "espresso". So "roaster" carries
        # nothing of its own despite a 100% acceptance rate.
        add_messages(self.conn, [(1, 1000, "espresso from that roaster"),
                                 (2, 2000, "espresso alone")])
        iid = add_interest(self.conn)
        judge(self.conn, iid, [1, 2])
        self.conn.executemany(
            "INSERT INTO interest_terms (interest_id, version, term) VALUES (?,1,?)",
            [(iid, "espresso"), (iid, "roaster")])
        self.conn.commit()
        stats = {t["term"]: t for t in
                 self.client.get(f"/api/interests/{iid}/terms").json()}
        self.assertEqual(stats["espresso"]["accepted"], 2)
        self.assertEqual(stats["espresso"]["only"], 1)
        self.assertEqual(stats["roaster"]["accepted"], 1)
        self.assertEqual(stats["roaster"]["only"], 0)


class TestFirstPass(InterestsApiTest):
    """Creating or rewording an interest judges its newest candidates NOW.

    The paid pass itself is stubbed: What these pin is that it gets STARTED on
    exactly the events that leave the feed empty, and skipped on the ones that
    do not. Getting that wrong is silent: The interest just looks like it found
    nothing."""

    def setUp(self):
        super().setUp()
        self.kicked: list[int] = []
        self.caps: list[int] = []

        async def fake_kick(interest_id: int, limit: int = 0) -> None:
            self.kicked.append(interest_id)
            self.caps.append(limit)

        real = server._kick_pass
        server._kick_pass = fake_kick
        self.addCleanup(setattr, server, "_kick_pass", real)

    def test_create_starts_a_pass(self):
        r = self.client.post("/api/interests",
                             json={"label": "Coffee", "description": "coffee gear"})
        self.assertEqual(self.kicked, [r.json()["interest_id"]])

    def test_rewording_an_unsubscribed_interest_does_not_spend(self):
        # Writing the box IS subscribing, so this endpoint has no unsubscribed
        # create any more. Suggestions arrive unsubscribed from the clustering,
        # and editing one must not start paying for it.
        iid = add_interest(self.conn, desc="coffee")
        self.conn.execute("UPDATE interests SET subscribed = 0 WHERE interest_id = ?",
                          (iid,))
        self.conn.commit()
        self.client.patch(f"/api/interests/{iid}", json={"description": "espresso"})
        self.assertEqual(self.kicked, [])

    def test_rewording_starts_a_pass(self):
        iid = add_interest(self.conn)
        self.client.patch(f"/api/interests/{iid}",
                          json={"label": "Coffee", "description": "espresso only"})
        self.assertEqual(self.kicked, [iid])

    def test_a_rewording_whose_naming_fails_clears_the_name(self):
        """The one case where losing a name is right. The title describes the
        prose, the prose just changed, and the old title now describes something
        the interest no longer collects: Keeping it would be a lie, and there
        is no typed name to preserve (decision 28). _name_unnamed fills it back
        in on the next read of the list."""
        iid = add_interest(self.conn, label="SpaceX", desc="launches")
        self.client.patch(f"/api/interests/{iid}",
                          json={"description": "Anything about SpaceX: launches, "
                                               "Starship, Starlink, the stock."})
        self.assertIsNone(self.conn.execute(
            "SELECT label FROM interests WHERE interest_id = ?",
            (iid,)).fetchone()[0])

    def test_a_patch_that_changes_nothing_neither_renames_nor_spends(self):
        # No rewording, so no re-judge and no naming call. Both would be pure
        # spend, and the rename would churn a title nobody asked to change.
        self.title("Something else")
        iid = add_interest(self.conn, label="Coffee",
                           desc="coffee gear and roasters")
        self.client.patch(f"/api/interests/{iid}",
                          json={"description": "coffee gear and roasters"})
        self.assertEqual(self.kicked, [])
        self.assertEqual(self.conn.execute(
            "SELECT label FROM interests WHERE interest_id = ?",
            (iid,)).fetchone()[0], "Coffee")

    def test_detail_reports_judging(self):
        iid = add_interest(self.conn)
        server._judging.add(iid)
        self.addCleanup(server._judging.discard, iid)
        self.assertTrue(self.client.get(f"/api/interests/{iid}").json()["judging"])
        self.assertTrue(self.client.get("/api/interests").json()
                        ["interests"][0]["judging"])


class TestSuggestions(InterestsApiTest):
    """The candidate tier: What counts as a suggestion, and the two ways out of
    it. The states are all in one table, so the risk is a row leaking into the
    wrong list: A paused interest offered back as a suggestion, or a rejected
    subject returning after tonight's clustering."""

    def setUp(self):
        super().setUp()
        self.kicked: list[int] = []
        self.caps: list[int] = []

        async def fake_kick(interest_id: int, limit: int = 0) -> None:
            self.kicked.append(interest_id)
            self.caps.append(limit)

        real = server._kick_pass
        server._kick_pass = fake_kick
        self.addCleanup(setattr, server, "_kick_pass", real)

    def suggest(self, label="Parking", summary="finding a parking spot"):
        cur = self.conn.execute(
            "INSERT INTO interests (label, description, source, subscribed) "
            "VALUES (?,?,'auto',0)", (label, summary))
        self.conn.commit()
        return cur.lastrowid

    def page(self):
        return self.client.get("/api/interests").json()

    def test_suggestions_are_listed_apart_from_tracked_interests(self):
        add_interest(self.conn, label="Coffee")
        self.suggest("Parking")
        page = self.page()
        self.assertEqual([c["label"] for c in page["interests"]], ["Coffee"])
        self.assertEqual([c["label"] for c in page["suggestions"]], ["Parking"])
        # `total` counts what the reader tracks, not what they were offered.
        self.assertEqual(page["total"], 1)

    def test_a_paused_user_interest_is_not_a_suggestion(self):
        # Unsubscribing an interest you wrote yourself must not put it back in
        # the tier that offers new subjects.
        iid = add_interest(self.conn, label="Coffee")
        self.conn.execute("UPDATE interests SET subscribed = 0 WHERE interest_id=?",
                          (iid,))
        self.conn.commit()
        self.assertEqual(self.page()["suggestions"], [])

    def test_track_subscribes_and_starts_a_pass(self):
        iid = self.suggest()
        card = self.client.post(f"/api/interests/{iid}/track").json()
        self.assertTrue(card["subscribed"])
        self.assertEqual(self.kicked, [iid])
        page = self.page()
        self.assertEqual([c["label"] for c in page["interests"]], ["Parking"])
        self.assertEqual(page["suggestions"], [])

    def test_tracking_does_not_bump_the_version(self):
        # The prose is unchanged, so any verdict already cached still stands.
        iid = self.suggest()
        self.client.post(f"/api/interests/{iid}/track")
        self.assertEqual(
            self.conn.execute("SELECT version FROM interests WHERE interest_id=?",
                              (iid,)).fetchone()[0], 1)

    def test_tracking_an_already_tracked_interest_does_not_spend_again(self):
        iid = add_interest(self.conn)
        self.client.post(f"/api/interests/{iid}/track")
        self.assertEqual(self.kicked, [])

    def test_dismiss_keeps_the_row_as_a_tombstone(self):
        # Deleting it would let the next clustering offer the same subject back.
        iid = self.suggest()
        self.assertEqual(
            self.client.post(f"/api/interests/{iid}/dismiss").status_code, 200)
        self.assertEqual(self.page()["suggestions"], [])
        self.assertIsNotNone(
            self.conn.execute("SELECT dismissed_at FROM interests WHERE "
                              "interest_id=?", (iid,)).fetchone()[0])

    def test_dismiss_can_be_undone(self):
        iid = self.suggest()
        self.client.post(f"/api/interests/{iid}/dismiss")
        self.client.delete(f"/api/interests/{iid}/dismiss")
        self.assertEqual([c["label"] for c in self.page()["suggestions"]],
                         ["Parking"])

    def test_tracking_a_dismissed_suggestion_clears_the_tombstone(self):
        # Otherwise the interest joins the tracked list and is hidden from it by
        # its own dismissal.
        iid = self.suggest()
        self.client.post(f"/api/interests/{iid}/dismiss")
        self.client.post(f"/api/interests/{iid}/track")
        self.assertEqual([c["label"] for c in self.page()["interests"]], ["Parking"])

    def test_opening_a_suggestion_judges_a_capped_sample(self):
        # An unopened suggestion has no verdicts, so its feed would be empty and
        # say nothing about whether the subject is worth tracking.
        iid = self.suggest()
        d = self.client.get(f"/api/interests/{iid}").json()
        self.assertEqual(self.kicked, [iid])
        self.assertEqual(self.caps, [server.INTEREST_PREVIEW])
        self.assertTrue(d["preview"])
        self.assertEqual(d["preview_cap"], server.INTEREST_PREVIEW)

    def test_a_preview_runs_once_per_version(self):
        # `unjudged` would otherwise hand the judge the NEXT 50 candidates on
        # every reopen, so a suggestion glanced at repeatedly would cost more
        # than one actually tracked.
        iid = self.suggest()
        expand(self.conn, iid, ["parking", "parkplatz"])
        self.client.get(f"/api/interests/{iid}")
        self.assertEqual(self.kicked, [])

    def test_a_pass_that_retrieved_nothing_still_counts_as_run(self):
        # It writes terms but no verdicts. Keying "already previewed" on verdicts
        # would re-kick on every open and leave the page polling `judging`
        # forever over a subject the corpus has no messages for.
        iid = self.suggest()
        expand(self.conn, iid, ["parking"])
        d = self.client.get(f"/api/interests/{iid}").json()
        self.assertEqual(self.kicked, [])
        self.assertFalse(d["judging"])

    def test_a_reworded_suggestion_is_previewed_again(self):
        # The version bump invalidated the cached terms along with the verdicts.
        iid = self.suggest()
        expand(self.conn, iid, ["parking"])
        self.conn.execute("UPDATE interests SET version = 2 WHERE interest_id=?",
                          (iid,))
        self.conn.commit()
        self.client.get(f"/api/interests/{iid}")
        self.assertEqual(self.kicked, [iid])

    def test_a_tracked_interest_is_not_a_preview(self):
        # Its feed is a full pass, and re-judging it on every open would be a
        # bill for nothing.
        iid = add_interest(self.conn)
        d = self.client.get(f"/api/interests/{iid}").json()
        self.assertFalse(d["preview"])
        self.assertEqual(self.kicked, [])

    def test_a_paused_user_interest_is_not_previewed(self):
        # Unsubscribed, but the reader wrote it and it already has a full pass
        # behind it: The one case where `not subscribed` must not mean preview.
        iid = add_interest(self.conn)
        self.conn.execute("UPDATE interests SET subscribed = 0 WHERE interest_id=?",
                          (iid,))
        self.conn.commit()
        self.assertFalse(self.client.get(f"/api/interests/{iid}").json()["preview"])
        self.assertEqual(self.kicked, [])

    def test_a_dismissed_suggestion_is_not_previewed(self):
        # Turned down for good. Opening the URL again must not restart spending.
        iid = self.suggest()
        self.client.post(f"/api/interests/{iid}/dismiss")
        self.assertFalse(self.client.get(f"/api/interests/{iid}").json()["preview"])
        self.assertEqual(self.kicked, [])

    def test_unknown_interest_is_404_not_a_silent_no_op(self):
        self.assertEqual(self.client.post("/api/interests/999/track").status_code, 404)
        self.assertEqual(
            self.client.post("/api/interests/999/dismiss").status_code, 404)
        self.assertEqual(
            self.client.delete("/api/interests/999/dismiss").status_code, 404)


class TestFirstPassLimit(unittest.TestCase):
    """The cap applies to what gets JUDGED, not to what gets retrieved."""

    def test_cap_leaves_the_rest_for_the_nightly(self):
        import interests

        conn = reset_db()
        self.addCleanup(conn.close)
        add_messages(conn, [(i, 1000 + i, "espresso talk") for i in range(1, 11)])
        iid = add_interest(conn)
        conn.execute("INSERT INTO interest_terms (interest_id, version, term) "
                     "VALUES (?,1,'espresso')", (iid,))
        conn.commit()
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM interests WHERE interest_id=?",
                           (iid,)).fetchone()

        seen: list[int] = []

        def fake_judge(client, interest, rows, languages, context):
            seen.extend(r["msg_id"] for r in rows)
            # Every candidate must arrive with its window, or the judge is back
            # to reading bare lines and nothing would say so.
            assert set(context) == {r["msg_id"] for r in rows}
            return {r["msg_id"]: (True, "ok") for r in rows}

        real = interests.judge
        interests.judge = fake_judge
        self.addCleanup(setattr, interests, "judge", real)

        budget = type("B", (), {"should_stop": lambda s: None,
                                "record": lambda s, ok: None})()
        limiter = type("L", (), {"wait": lambda s: None})()
        accepted, judged = interests.run_interest(
            conn, None, row, budget, limiter, limit=4)

        self.assertEqual(judged, 4)
        self.assertEqual(accepted, 4)
        # Newest first: The cap takes the most recent, which is what the reader
        # sees at the top of the feed.
        self.assertEqual(sorted(seen), [7, 8, 9, 10])
        left = conn.execute(
            "SELECT COUNT(*) FROM interest_hits WHERE interest_id=?", (iid,)).fetchone()[0]
        self.assertEqual(left, 4)


if __name__ == "__main__":
    unittest.main()


class TestReArchiveRepairsTheChat(InterestsApiTest):
    """Re-archiving an already-archived chat updates no message_triage row, so it
    fires no trigger. That made "archive it again" useless against a chat whose
    chat_stats had gone stale: The one repair a reader would think to try, and
    the reason the 2026-08-06 wedge could not be cleared from the UI. So the
    endpoint flags the chat outright, and then settles it in its own commit (see
    test_chat_list_race)."""

    def test_archiving_a_settled_chat_repairs_stale_stats(self):
        add_messages(self.conn, [(1, 1000, "hi"), (2, 2000, "there")])
        self.client.post("/api/chats/g1%40g.us/archive")
        self.client.get("/api/chats")
        # Corrupt the cache the way an unobserved write would.
        self.conn.execute("UPDATE chat_stats SET unarch_in = 7 WHERE chat_id = ?",
                          ("g1@g.us",))
        self.conn.commit()
        self.assertTrue(self.conn.execute(chat_stats.DRIFT).fetchall())

        self.client.post("/api/chats/g1%40g.us/archive")
        self.assertEqual([], self.conn.execute(chat_stats.DRIFT).fetchall(),
                         "the second archive must repair the chat, not just flag it")
        self.assertEqual(
            0, self.conn.execute("SELECT COUNT(*) FROM chat_stats_dirty").fetchone()[0],
            "and leave nothing for a later reader to straddle")

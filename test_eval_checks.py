#!/usr/bin/env python3
"""The two halves of eval_checks.py that are not a model call: Which messages a
pinned day holds, and what its check predicates mean.

The predicates matter because every one of them must FAIL on a message the model
left out of every group. A cut that drops half the day would otherwise sail
through "these three belong together".

    uv run --with pytest pytest test_eval_checks.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import io
import unittest
from unittest import mock
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import eval_checks as E

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy
CHAT = "120363000000000000@g.us"
# Not UTC, so a cut that ignores THREAD_TZ fails even under the UTC default.
ZONE = "America/New_York"
TZ = ZoneInfo(ZONE)
PINNED = [{"chat_id": CHAT, "day": "2026-03-10"}]


def at(local: str) -> int:
    """Epoch seconds for a local THREAD_TZ wall clock, 'YYYY-MM-DD HH:MM'."""
    return int(dt.datetime.fromisoformat(local).replace(tzinfo=TZ).timestamp())


@mock.patch.object(E, "THREAD_TZ", ZONE)
class DayMessagesTest(unittest.TestCase):
    """The day a message belongs to. Production cuts the day at 04:00 local, and
    17% of busy days run past midnight, so this is not a formality."""

    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("messages", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO chats (chat_id, chat_type, in_scope) "
                     "VALUES (?, 'group', 1)", (CHAT,))
        conn.commit()
        self.conn = conn
        self.next_id = 0

    def msg(self, local, *, text="hello", is_meta=0):
        self.next_id += 1
        mid = self.next_id
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, "
            "ts, text, is_meta, content_hash) VALUES (?,?,?,'Alice',0,?,?,?,?)",
            (mid, CHAT, f"S{mid}", at(local), text, is_meta, f"h{mid}"))
        self.conn.commit()
        return mid

    def day(self, day="2026-03-10"):
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        return [m[0] for m in E.day_messages(conn, CHAT, day)]

    def test_a_message_after_midnight_belongs_to_the_evening_before(self):
        evening = self.msg("2026-03-10 23:50")
        after = self.msg("2026-03-11 01:10")
        self.assertEqual(self.day(), [evening, after])

    def test_the_day_starts_at_four_in_the_morning(self):
        before = self.msg("2026-03-10 03:59")
        after = self.msg("2026-03-10 04:01")
        self.assertEqual(self.day(), [after])
        self.assertEqual(self.day("2026-03-09"), [before])

    def test_meta_messages_are_left_out(self):
        real = self.msg("2026-03-10 12:00")
        self.msg("2026-03-10 12:01", text="Alice joined", is_meta=1)
        self.assertEqual(self.day(), [real])

    def test_a_day_the_archive_does_not_have_is_empty(self):
        self.msg("2026-03-10 12:00")
        self.assertEqual(self.day("2020-01-01"), [])

    def test_build_writes_one_line_per_day_that_has_messages(self):
        self.msg("2026-03-10 12:00")
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "sample.jsonl"
            with mock.patch.object(
                    E, "DAYS", [*PINNED, {"chat_id": CHAT, "day": "2020-01-01"}]):
                E.build(DB, out)
            [row] = [json.loads(x) for x in out.open()]
        self.assertEqual(row["day"], "2026-03-10")
        self.assertEqual(row["n"], 1)
        self.assertTrue(row["hash"])


class PredicateTest(unittest.TestCase):
    """A cut is read as message number → group index. `part` builds it, and a
    number the model listed nowhere is simply absent."""

    CUT = E.part([{"messages": [1, 2, 3]}, {"messages": [4, 5]}, {"messages": [6]}])

    def test_part_maps_every_listed_number_to_its_group(self):
        self.assertEqual(self.CUT, {1: 0, 2: 0, 3: 0, 4: 1, 5: 1, 6: 2})

    def test_same_holds_within_a_group(self):
        self.assertTrue(E.same(1, 2, 3)(self.CUT))
        self.assertFalse(E.same(3, 4)(self.CUT))

    def test_same_fails_on_a_message_the_model_dropped(self):
        self.assertFalse(E.same(1, 99)(self.CUT))

    def test_apart_wants_two_different_groups(self):
        self.assertTrue(E.apart(1, 4)(self.CUT))
        self.assertFalse(E.apart(1, 2)(self.CUT))

    def test_apart_fails_when_the_first_one_was_dropped(self):
        self.assertFalse(E.apart(99, 1)(self.CUT))

    def test_spread_counts_the_groups_a_span_lands_in(self):
        self.assertTrue(E.spread(1, 6, 3, 3)(self.CUT))
        self.assertFalse(E.spread(1, 6, 4, 5)(self.CUT))
        self.assertFalse(E.spread(1, 6, 1, 2)(self.CUT))

    def test_solo_wants_a_group_of_one(self):
        self.assertTrue(E.solo(6)(self.CUT))
        self.assertFalse(E.solo(1)(self.CUT))

    def test_solo_fails_on_a_message_the_model_dropped(self):
        self.assertFalse(E.solo(99)(self.CUT))

    def test_a_failed_check_shows_how_far_off_it_was(self):
        self.assertEqual(E.same(3, 4, 6).shows(self.CUT), 3)
        self.assertEqual(E.spread(1, 6, 1, 2).shows(self.CUT), 3)
        self.assertEqual(E.solo(4).shows(self.CUT), 2)
        self.assertEqual(E.solo(99).shows(self.CUT), 0)


@mock.patch.object(E, "DAYS", PINNED)
class RunsTest(unittest.TestCase):
    """A second run is a fresh call with its own cache key, and the first run
    keeps the key cuts had before --runs existed."""

    def test_each_run_is_asked_once_and_cached_under_its_own_key(self):
        d = PINNED[0]
        days = {(d["chat_id"], d["day"]): {"msgs": [("m",)]}}
        cut = [{"messages": [1]}]
        cache = {}
        with mock.patch.object(E.llm_provider, "make_client"), \
                mock.patch.object(E.D, "disentangle_one", return_value=cut) as ask:
            _, n0 = E.cuts_for("m1", days, cache, 0)
            _, n1 = E.cuts_for("m1", days, cache, 1)
            _, again = E.cuts_for("m1", days, cache, 1)
        base = f"m1|{E.DISENTANGLE_PROMPT_VER}|{d['chat_id']}|{d['day']}"
        self.assertEqual((n0, n1, again, ask.call_count), (1, 1, 0, 2))
        self.assertEqual(set(cache), {base, base + "|run2"})

    def test_a_failed_cut_is_asked_again(self):
        d = PINNED[0]
        days = {(d["chat_id"], d["day"]): {"msgs": [("m",)]}}
        cache = {}
        with mock.patch.object(E.llm_provider, "make_client"), \
                mock.patch.object(E.D, "disentangle_one",
                                  side_effect=[None, [{"messages": [1]}]]) as ask:
            first, _ = E.cuts_for("m1", days, cache, 0)
            second, n = E.cuts_for("m1", days, cache, 0)
        self.assertEqual((list(first.values()), n, ask.call_count), ([None], 1, 2))
        self.assertIsNotNone(next(iter(second.values())))


@mock.patch.object(E, "DAYS", PINNED)
class DraftTest(unittest.TestCase):
    """A draft prompt is cached under a hash of its text, so an edit re-asks."""

    def _ask(self, cache, template):
        d = PINNED[0]
        days = {(d["chat_id"], d["day"]): {"msgs": [("m",)]}}
        with mock.patch.object(E.llm_provider, "make_client"), \
                mock.patch.object(E.D, "disentangle_one",
                                  return_value=[{"messages": [1]}]) as ask:
            E.cuts_for("m1", days, cache, 0, template)
        return ask

    def test_the_draft_reaches_the_model(self):
        ask = self._ask({}, "draft {body}")
        self.assertEqual(ask.call_args.kwargs["template"], "draft {body}")

    def test_an_edited_draft_is_asked_again(self):
        cache = {}
        self._ask(cache, "one {body}")
        self.assertEqual(self._ask(cache, "one {body}").call_count, 0)
        self.assertEqual(self._ask(cache, "two {body}").call_count, 1)
        self.assertTrue(all("|draft-" in k for k in cache))

    def test_a_draft_that_does_not_format_stops_before_any_call(self):
        with mock.patch.object(E.sys, "stdin", io.StringIO('{"x": "{nope}"}')):
            with self.assertRaises(SystemExit):
                E.load_drafts("-")


if __name__ == "__main__":
    unittest.main()

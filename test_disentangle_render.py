#!/usr/bin/env python3
"""What the disentangler is shown, and why it is shown that way.

`_render` used to emit `N. [who] body` and nothing else, so the model could not
see that two messages were 21 seconds apart or that one answered the other.
Measured over 40 busy days, adding the clock, silence markers and reply refs
halves the rate at which a reply pair is torn apart (18% -> 9%). These tests pin
the format, since the whole win lives in it.

    uv run python -m unittest test_disentangle_render
"""
from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path

import disentangle as D
from disentangle import _GAP_MARKER_S, _elapsed, _hash, _render

# (msg_id, from_me, sender, body, ts, key_id, reply_key_id)
NOON = 1756900800  # a fixed epoch, so the rendered clock is stable


def _m(mid, body, offset=0, *, sender="Ann", from_me=0, key=None, reply=None):
    return (mid, from_me, sender, body, NOON + offset, key or f"K{mid}", reply)


class Render(unittest.TestCase):
    def test_every_line_carries_its_clock(self):
        out = _render([_m(1, "hi"), _m(2, "ho", 60)]).splitlines()
        self.assertEqual(len(out), 2)
        for line in out:
            self.assertRegex(line, r"^\d+\. \d\d:\d\d \[Ann\] ")

    def test_a_long_silence_gets_its_own_marker(self):
        out = _render([_m(1, "hi"), _m(2, "ho", 4 * 3600 + 1200)])
        self.assertIn("-- 4h 20m later --", out)

    def test_a_short_pause_gets_no_marker(self):
        out = _render([_m(1, "hi"), _m(2, "ho", _GAP_MARKER_S - 1)])
        self.assertNotIn("later --", out)

    def test_a_reply_names_the_message_it_answers(self):
        out = _render([_m(1, "hi"), _m(2, "ho", 60, reply="K1")]).splitlines()
        self.assertIn("(re: 1)", out[1])

    def test_a_reply_to_something_outside_the_day_is_not_marked(self):
        """The parent may sit in another day-thread. Numbering is day-local, so
        there is no number to point at and the marker must be omitted."""
        out = _render([_m(1, "hi"), _m(2, "ho", 60, reply="ELSEWHERE")])
        self.assertNotIn("(re:", out)

    def test_my_own_messages_still_say_Me(self):
        self.assertIn("[Me]", _render([_m(1, "hi", from_me=1)]))

    def test_bodies_are_still_capped(self):
        self.assertIn("x" * 200, _render([_m(1, "x" * 300)]))
        self.assertNotIn("x" * 201, _render([_m(1, "x" * 300)]))

    def test_numbering_counts_messages_not_lines(self):
        """A silence marker is an extra LINE. The numbers the model answers with
        index messages, so the marker must not shift them."""
        out = _render([_m(1, "a"), _m(2, "b", 5 * 3600), _m(3, "c", 5 * 3600 + 60)])
        self.assertTrue(out.splitlines()[-1].startswith("3. "))


class Elapsed(unittest.TestCase):
    def test_under_an_hour_reads_in_minutes(self):
        self.assertEqual(_elapsed(1800), "30m")

    def test_over_an_hour_reads_in_both(self):
        self.assertEqual(_elapsed(4 * 3600 + 1200), "4h 20m")


class Hash(unittest.TestCase):
    """The cache key must cover everything the render puts in the prompt, else a
    day that only moved in time or quoting replays a stale answer."""

    BASE = [_m(1, "hi"), _m(2, "ho", 60)]

    def test_the_same_day_hashes_the_same(self):
        self.assertEqual(_hash(self.BASE), _hash(list(self.BASE)))

    def test_a_changed_timestamp_changes_the_hash(self):
        self.assertNotEqual(_hash(self.BASE), _hash([_m(1, "hi"), _m(2, "ho", 900)]))

    def test_a_new_reply_edge_changes_the_hash(self):
        self.assertNotEqual(
            _hash(self.BASE), _hash([_m(1, "hi"), _m(2, "ho", 60, reply="K1")]))

    def test_changed_text_still_changes_the_hash(self):
        self.assertNotEqual(_hash(self.BASE), _hash([_m(1, "hi"), _m(2, "different", 60)]))


class Cached(unittest.TestCase):
    """A model switch keeps each day's cut until the day's messages change. A
    prompt change does not: Its cuts answer a different question."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(Path("db/schema.sql").read_text())

    def _store(self, model, ver, groups):
        self.conn.execute(
            "INSERT INTO llm_artifacts (scope, scope_id, kind, model, prompt_ver, "
            "input_hash, output) VALUES ('day', 'h', 'disentangle', ?, ?, 'h', ?)",
            (model, ver, f'["{groups}"]'))

    def test_another_models_cut_under_this_prompt_is_kept(self):
        self._store("old-model", D.DISENTANGLE_PROMPT_VER, "old")
        self.assertEqual(D._cached(self.conn, "h"), ["old"])

    def test_the_current_models_cut_wins(self):
        self._store(D.DISENTANGLE_MODEL, D.DISENTANGLE_PROMPT_VER, "mine")
        self._store("old-model", D.DISENTANGLE_PROMPT_VER, "old")
        self.assertEqual(D._cached(self.conn, "h"), ["mine"])

    def test_a_cut_under_another_prompt_is_a_miss(self):
        self._store(D.DISENTANGLE_MODEL, "v0", "stale")
        self.assertIsNone(D._cached(self.conn, "h"))


if __name__ == "__main__":
    unittest.main()

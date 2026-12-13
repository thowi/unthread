#!/usr/bin/env python3
"""The judge pass: Blinded, and never paid for a day both cuts agree on.

    uv run --with pytest pytest test_eval_disentangle.py
"""
from __future__ import annotations

import unittest
from unittest import mock

import eval_disentangle as E

MSGS = [(i, 0, "Ann", f"m{i}", 1756900800 + i, f"K{i}", None) for i in range(1, 5)]
TWO = [{"messages": [1, 2]}, {"messages": [3, 4]}]
ONE = [{"messages": [1, 2, 3, 4]}]


class JudgeTest(unittest.TestCase):

    def _judge(self, cut_a, cut_b, verdict, cache=None):
        days = [("c", f"2020-01-0{i}", MSGS) for i in range(1, 7)]
        cuts = {"ship": {(c, d): cut_a for c, d, _m in days},
                "draft": {(c, d): cut_b for c, d, _m in days}}
        with mock.patch.object(E.llm_provider, "make_client"), \
                mock.patch.object(E.llm_provider, "generate_json",
                                  side_effect=verdict) as ask:
            tally, rows = E.judge("j", days, cuts, seed=1, cache=cache)
        return tally[("ship", "draft")], rows, ask

    def test_a_rerun_asks_the_judge_nothing(self):
        cache, tie = {}, lambda *a, **k: {"winner": "tie", "why": "."}
        self._judge(TWO, ONE, tie, cache)
        t, rows, ask = self._judge(TWO, ONE, tie, cache)
        self.assertEqual((ask.call_count, t["tie"], len(rows)), (0, 6, 6))

    def test_a_day_both_cut_alike_is_not_judged(self):
        reordered = [{"label": "x", "messages": [4, 3]}, {"messages": [2, 1]}]
        t, rows, ask = self._judge(TWO, reordered, lambda *a, **k: {})
        self.assertEqual((t["same"], ask.call_count, rows), (6, 0, []))

    def test_the_winner_is_unblinded_whatever_the_order_shown(self):
        # The judge always prefers the four-message group, shown first or not.
        def pick(_c, _m, prompt, *_a, **_k):
            a = prompt.split("SPLIT A:")[1].split("SPLIT B:")[0]
            return {"winner": "A" if "[1, 2, 3, 4]" in a else "B", "why": "."}
        t, rows, _ask = self._judge(TWO, ONE, pick)
        self.assertEqual((t["a"], t["b"]), (0, 6))
        self.assertEqual({w for _m, _c, _d, w, _a, _y in rows}, {"draft"})
        # The reason's "A" is the four-message cut whenever the judge picked A.
        self.assertEqual({a for *_x, a, _y in rows}, {"ship", "draft"})


if __name__ == "__main__":
    unittest.main()

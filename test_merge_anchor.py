#!/usr/bin/env python3
"""A merge leader must stay anchored to the thread that opened it.

plan_merges used to move a leader's vector to the running centroid of everything
it absorbed. Each candidate then only had to match that moving mean, so a chain of
individually-plausible merges walked the leader away from its origin until it
matched anything: The "13 unrelated postings under one label" shape in
a private quality note. Measured on the archive, days at cosine 0.80 to the
opening thread were being absorbed under a 0.85 threshold.

These tests pin the fix from the geometry side, so a future refactor that
reintroduces a running centroid fails here rather than in the corpus.

    uv run python -m unittest test_merge_anchor
"""
from __future__ import annotations

import math
import unittest

import numpy as np

from merge_threads import plan_merges

DAY = 86400
TAU = 0.85
WINDOW = 7


def _v(deg: float) -> np.ndarray:
    """A unit vector at `deg` from the x-axis. Two dimensions is enough: Cosine
    similarity only ever sees the angle between two vectors."""
    r = math.radians(deg)
    return np.array([math.cos(r), math.sin(r)])


def _th(tid: int, deg: float, day: int, n: int = 1) -> dict:
    return dict(id=tid, vec=_v(deg), n=n, start_ts=day * DAY)


class AnchoredLeader(unittest.TestCase):
    # A: 0°, B: 25.84° (cos to A = 0.90), C: 36.87° (cos to A = 0.80).
    # The A+B centroid sits at 12.92°, and C is 23.95° from THAT: Cosine 0.914.
    # So C matches the centroid comfortably and misses the origin clearly, which
    # is exactly the case the two rules disagree on.
    A, B, C = 0.0, 25.84, 36.87

    def test_the_geometry_actually_separates_the_two_rules(self):
        """Guard the fixture itself: If these angles ever stop straddling tau the
        tests below would pass for the wrong reason."""
        a, b, c = _v(self.A), _v(self.B), _v(self.C)
        self.assertGreaterEqual(float(np.dot(a, b)), TAU)
        self.assertLess(float(np.dot(a, c)), TAU)
        centroid = a + b
        centroid /= np.linalg.norm(centroid)
        self.assertGreaterEqual(float(np.dot(centroid, c)), TAU)

    def test_absorbing_a_thread_does_not_drag_the_leader(self):
        """C matches the A+B centroid but not A itself, so it must NOT merge."""
        threads = {"chat": [_th(1, self.A, 0), _th(2, self.B, 1), _th(3, self.C, 2)]}
        self.assertEqual(plan_merges(threads, TAU, WINDOW), {2: 1})

    def test_a_long_chain_cannot_walk_the_leader(self):
        """Ten small steps, each well inside tau of its predecessor, must not add
        up to a leader that swallows the far end."""
        threads = {"chat": [_th(i + 1, i * 8.0, i) for i in range(10)]}
        merges = plan_merges(threads, TAU, WINDOW)
        # Everything that merges must sit within tau of the leader it joined.
        for loser, winner in merges.items():
            self.assertGreaterEqual(
                float(np.dot(_v((loser - 1) * 8.0), _v((winner - 1) * 8.0))), TAU,
                f"thread {loser} joined {winner} despite being below tau of it")

    def test_similar_threads_still_merge(self):
        """The anchor must not stop the merging this step exists to do."""
        threads = {"chat": [_th(1, 0.0, 0), _th(2, 5.0, 1), _th(3, 10.0, 2)]}
        self.assertEqual(plan_merges(threads, TAU, WINDOW), {2: 1, 3: 1})

    def test_message_counts_still_accumulate(self):
        """`n` is the reported message count, so it must still add up even though
        it no longer weights anything."""
        threads = {"chat": [_th(1, 0.0, 0, n=5), _th(2, 5.0, 1, n=7)]}
        self.assertEqual(plan_merges(threads, TAU, WINDOW), {2: 1})

    def test_merging_never_crosses_chats(self):
        threads = {"a": [_th(1, 0.0, 0)], "b": [_th(2, 0.0, 1)]}
        self.assertEqual(plan_merges(threads, TAU, WINDOW), {})


if __name__ == "__main__":
    unittest.main()

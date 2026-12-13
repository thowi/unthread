#!/usr/bin/env python3
"""Tests for genai_usage: Reporting what one span of work spent.

The tally is process-global. In a one-run process that is the whole story. In
the web server, where a first pass and a suggestion preview both spend into it,
reporting it whole reports every pass since boot.
"""
from __future__ import annotations

import unittest

import genai_usage


class TestSpanReporting(unittest.TestCase):
    def setUp(self):
        genai_usage.reset()
        self.addCleanup(genai_usage.reset)

    def test_a_span_reports_only_what_it_spent(self):
        genai_usage.record_tokens("gemini-2.5-flash-lite", 1000, 500)
        before = genai_usage.snapshot()
        genai_usage.record_tokens("gemini-2.5-flash-lite", 300, 100)

        span = genai_usage.summary(before)["gemini-2.5-flash-lite"]
        self.assertEqual((span["calls"], span["input_tokens"], span["output_tokens"]),
                         (1, 300, 100))

    def test_without_a_snapshot_the_whole_tally_is_reported(self):
        genai_usage.record_tokens("gemini-2.5-flash-lite", 1000, 500)
        genai_usage.record_tokens("gemini-2.5-flash-lite", 300, 100)
        self.assertEqual(genai_usage.summary()["_total"]["calls"], 2)

    def test_a_model_that_did_not_spend_in_the_span_is_left_out(self):
        genai_usage.record_tokens("gemini-embedding-001", 1000, 0)
        before = genai_usage.snapshot()
        genai_usage.record_tokens("gemini-2.5-flash-lite", 300, 100)

        self.assertEqual(list(genai_usage.summary(before)),
                         ["gemini-2.5-flash-lite", "_total"])

    def test_a_span_that_spent_nothing_totals_nothing(self):
        genai_usage.record_tokens("gemini-2.5-flash-lite", 1000, 500)
        before = genai_usage.snapshot()
        self.assertEqual(genai_usage.summary(before)["_total"],
                         {"calls": 0, "usd": 0.0})

    def test_a_snapshot_does_not_move_with_the_tally(self):
        before = genai_usage.snapshot()
        genai_usage.record_tokens("gemini-2.5-flash-lite", 300, 100)
        self.assertEqual(before, {})


if __name__ == "__main__":
    unittest.main()

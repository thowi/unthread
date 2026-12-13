#!/usr/bin/env python3
"""Tests for pipeline_log.py: The per-step record of what a run changed.

The report is the only place a nightly run's effect is retained, so its two
failure modes both matter: A metric added after a run must not crash the report
of that run, and it must not print as a zero it never measured.

    uv run --with pytest pytest test_pipeline_log.py
"""
from __future__ import annotations

import io
import os
import sqlite3
import unittest
from contextlib import redirect_stdout

import pipeline_log

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")


def make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute("INSERT INTO chats (chat_id, name) VALUES ('g1@g.us', 'Team')")
    conn.execute("INSERT INTO interests (label, description, subscribed) "
                 "VALUES ('Coffee', 'coffee', 1)")
    conn.commit()
    return conn


def judge(conn, msg_id: int, verdict: int) -> None:
    conn.execute("INSERT INTO messages (msg_id, chat_id, from_me, ts, text, "
                 "is_meta) VALUES (?, 'g1@g.us', 0, ?, 'x', 0)", (msg_id, msg_id))
    conn.execute("INSERT INTO interest_hits (interest_id, msg_id, version, "
                 "verdict) VALUES (1, ?, 1, ?)", (msg_id, verdict))
    conn.commit()


def render(conn, runs: int = 5) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        pipeline_log.report(conn, runs)
    return buf.getvalue()


def column(out: str, metric: str, step: str) -> str:
    """The `metric` cell of the `step` row, sliced off by the header's offset.

    Reading the cell rather than the whole line: Every column holds numbers, so
    a substring check for "+1" passes on a neighbour's value."""
    lines = out.splitlines()
    header = next(ln for ln in lines if metric in ln)
    end = header.index(metric) + len(metric)
    row = next(ln for ln in lines if ln.startswith(step))
    return row[end - pipeline_log._W:end]


class TestAcceptsAreRecorded(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def test_judged_and_accepted_are_separate_columns(self):
        # A pass that judges 3 and accepts 1 costs the same as one that accepts
        # 3. Only the second column says which happened.
        pipeline_log.record(self.conn, "interests", 1, "start")
        for m, v in ((1, 1), (2, 0), (3, 0)):
            judge(self.conn, m, v)
        pipeline_log.record(self.conn, "interests", 1, "judge")
        row = self.conn.execute(
            "SELECT interest_hits, interest_accepts FROM pipeline_steps "
            "WHERE step = 'judge'").fetchone()
        self.assertEqual(row, (3, 1))

    def test_the_report_shows_the_accepts_delta(self):
        pipeline_log.record(self.conn, "interests", 1, "start")
        judge(self.conn, 1, 1)
        judge(self.conn, 2, 0)
        pipeline_log.record(self.conn, "interests", 1, "judge")
        out = render(self.conn)
        self.assertEqual(column(out, "interest_hits", "judge").strip(), "+2")
        self.assertEqual(column(out, "interest_accepts", "judge").strip(), "+1")

    def test_every_column_stays_in_its_own_cell(self):
        # A metric name wider than the column silently shifts every column after
        # it, and the numbers then belong to the wrong headings.
        pipeline_log.record(self.conn, "interests", 1, "start")
        header = next(ln for ln in render(self.conn).splitlines()
                      if "interest_accepts" in ln)
        for metric in pipeline_log._METRICS:
            self.assertIn(f" {metric}", header,
                          f"{metric} is not separated from its neighbour")


class TestMetricAddedLater(unittest.TestCase):
    """A run recorded before a metric existed carries NULL for it."""

    def setUp(self):
        self.conn = make_db()
        pipeline_log.record(self.conn, "interests", 1, "start")
        judge(self.conn, 1, 1)
        pipeline_log.record(self.conn, "interests", 1, "judge")
        # What an old run looks like after migrate.py adds the column.
        self.conn.execute("UPDATE pipeline_steps SET interest_accepts = NULL")
        self.conn.commit()

    def test_the_report_does_not_crash_on_the_older_run(self):
        # The baseline row formats counts absolutely, and `f"{None:>15,}"` is a
        # TypeError, so this is the whole report, not one cell.
        self.assertIn("interest_accepts", render(self.conn))

    def test_a_missing_metric_prints_blank_not_zero(self):
        # A fabricated 0 in the baseline would make the next step's delta read
        # as the entire corpus arriving in one step.
        out = render(self.conn)
        self.assertEqual(column(out, "interest_accepts", "start").strip(), "")
        self.assertEqual(column(out, "interest_accepts", "judge").strip(), "")
        # The metrics that DID exist still report normally.
        self.assertEqual(column(out, "interest_hits", "judge").strip(), "+1")


if __name__ == "__main__":
    unittest.main()

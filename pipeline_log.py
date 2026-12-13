#!/usr/bin/env python3
"""pipeline_log.py: Record what a pipeline step did to the DB.

Called by analyze.sh / refine.sh after each step (and once as 'start'), it writes
a snapshot of the corpus counts into `pipeline_steps`. A step's effect is the diff
against the previous row. A run's effect is the diff against its 'start'.

Why: The pipeline DROPS AND RE-CUTS every thread on each run, so the thread count
moves by design, but nothing recorded by how much. threads.created_at shows
creations and says nothing about deletions, so a 3326 → 2203 overnight swing could
only be judged against a number that happened to be written down by hand. Now it
is a query.

Deliberately external to the steps themselves: It only READS, so it needs no hook
into thread.py/merge_threads.py/... and can't affect what it measures. The cost is
a handful of COUNT(*)s per step.

Usage (see refine.sh):
    uv run pipeline_log.py [--db PATH] --pipeline refine --run-id 1234 --step thread
    uv run pipeline_log.py [--db PATH] --report [N]     # last N runs, newest first
"""

from __future__ import annotations

import argparse
import sqlite3
import time

from config import DEFAULT_DB

# Keep roughly a quarter of nightly runs. Long enough to answer "is this run
# unusual?" against a real baseline, short enough that the table stays trivial.
_RETAIN_DAYS = 90

# label -> COUNT query. Column names in pipeline_steps match the labels.
_METRICS = {
    "messages": "SELECT COUNT(*) FROM messages",
    "in_scope_msgs": "SELECT COUNT(*) FROM messages m JOIN chats c USING (chat_id) "
                     "WHERE c.in_scope = 1",
    "threads": "SELECT COUNT(*) FROM threads",
    "threaded_msgs": "SELECT COUNT(*) FROM messages WHERE thread_id IS NOT NULL",
    "topics": "SELECT COUNT(*) FROM topics",
    "marks": "SELECT COUNT(*) FROM message_triage",
    "llm_artifacts": "SELECT COUNT(*) FROM llm_artifacts",
    "embeddings": "SELECT COUNT(*) FROM embedding_cache",
    # Rejects included, so the diff is what the judge was PAID for, not what it
    # accepted. The interests pipeline moves nothing else here.
    "interest_hits": "SELECT COUNT(*) FROM interest_hits",
    # ...and the accepts alone, which is what the run put in front of the reader.
    # Both are needed and neither implies the other: A pass that judges 400 and
    # accepts 3 costs the same as one that accepts 300, and only this column says
    # which happened. Without it a quiet night and a bad expansion look identical.
    "interest_accepts": "SELECT COUNT(*) FROM interest_hits WHERE verdict = 1",
}


def _snapshot(conn: sqlite3.Connection) -> dict[str, int]:
    return {k: conn.execute(q).fetchone()[0] for k, q in _METRICS.items()}


def record(conn: sqlite3.Connection, pipeline: str, run_id: int, step: str) -> None:
    now_ms = int(time.time() * 1000)
    prev = conn.execute(
        "SELECT ts_ms FROM pipeline_steps WHERE run_id = ? ORDER BY id DESC LIMIT 1",
        (run_id,)).fetchone()
    vals = _snapshot(conn)
    cols = ", ".join(vals)
    conn.execute(
        f"INSERT INTO pipeline_steps (run_id, pipeline, step, ts_ms, elapsed_ms, {cols}) "
        f"VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(vals))})",
        (run_id, pipeline, step, now_ms,
         now_ms - prev[0] if prev else None, *vals.values()))
    conn.execute("DELETE FROM pipeline_steps WHERE ts_ms < ?",
                 (now_ms - _RETAIN_DAYS * 86400 * 1000,))
    conn.commit()


# Column width, derived rather than fixed: A metric whose NAME is longer than the
# width runs into its neighbour and silently shifts every column after it, which
# is how `interest_hitsinterest_accepts` appeared in a header.
_W = max(15, max(len(k) for k in _METRICS) + 1)


def _cell(v: int | None) -> str:
    """One count, or blank for a metric that did not exist when the run ran.

    Runs recorded before a metric was added carry NULL for it, and a NULL has to
    print as nothing rather than as 0: A fabricated zero in the baseline row
    turns the next step's delta into the whole corpus."""
    return f"{'':>{_W}}" if v is None else f"{v:>{_W},}"


def _delta(now: int | None, before: int | None) -> str:
    if now is None or before is None:
        return f"{'':>{_W}}"
    return f"{now - before:>+{_W},}" if now != before else f"{'·':>{_W}}"


def report(conn: sqlite3.Connection, runs: int) -> None:
    """Print the last `runs` runs as per-step deltas: What each step changed."""
    ids = [r[0] for r in conn.execute(
        "SELECT DISTINCT run_id FROM pipeline_steps ORDER BY run_id DESC LIMIT ?",
        (runs,))]
    if not ids:
        print("pipeline_steps: no runs recorded yet")
        return
    keys = list(_METRICS)
    for run_id in ids:
        rows = conn.execute(
            f"SELECT pipeline, step, elapsed_ms, {', '.join(keys)} FROM pipeline_steps "
            f"WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(run_id))
        print(f"\n=== {rows[0][0]} run {run_id} ({when}) ===")
        print(f"{'step':<18}{'secs':>7}  " + "".join(f"{k:>{_W}}" for k in keys))
        prev = None
        for pipeline, step, elapsed_ms, *counts in rows:
            secs = "" if elapsed_ms is None else f"{elapsed_ms / 1000:.1f}"
            # 'start' is the baseline, printed absolute. Every later step is the
            # delta it caused, which is the whole point of the table.
            cells = (map(_cell, counts) if prev is None
                     else (_delta(c, p) for c, p in zip(counts, prev)))
            print(f"{step:<18}{secs:>7}  " + "".join(cells))
            prev = counts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--pipeline", choices=("analyze", "refine", "interests"))
    ap.add_argument("--run-id", type=int)
    ap.add_argument("--step")
    ap.add_argument("--report", nargs="?", type=int, const=5, metavar="N",
                    help="print the last N runs (default 5) instead of recording")
    args = ap.parse_args()

    if args.report is not None:
        # Read-only by construction: This is what `ut runs` exposes over SSH.
        report(sqlite3.connect(f"file:{args.db}?mode=ro", uri=True), args.report)
        return 0
    conn = sqlite3.connect(args.db)
    if not (args.pipeline and args.run_id and args.step):
        ap.error("--pipeline, --run-id and --step are required unless --report")
    record(conn, args.pipeline, args.run_id, args.step)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

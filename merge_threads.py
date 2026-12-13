#!/usr/bin/env python3
"""Phase B2: Merge day-window threads across days.

Online Topic Detection & Tracking over thread vectors, per chat (mirrors
~/Code/news cluster_leader). Day-window threads are a coarse over-split: A
conversation that spans midnight, or resumes two days later, becomes several
threads. This stitches them back together:

  - Process a chat's threads in start order, keeping a set of *open leaders*
    (threads last active within MERGE_WINDOW_DAYS).
  - A thread whose vector has cosine ≥ MERGE_SIM_THRESHOLD with an open leader
    merges into it (the leader keeps its stable_key: It is the earliest) and its
    messages are re-pointed.
  - Otherwise it starts a new leader.
  - A leader is ANCHORED: It keeps the vector of the thread that opened it, and
    absorbing a thread never moves it. That anchor, not recency, is what stops a
    continuously-active group from snowballing into one mega-thread.

Every thread survives, however small. This step used to end by *dissolving* the
tail: Any thread left under THREAD_MIN_MSGS had its messages set back to
thread_id = NULL: To keep 2-message fragments out of topic clustering. That
silently cost the user ~8% of the corpus: A threaded chat's UI renders threads and
nothing else, so a dissolved message was still counted on the chat card and
reachable only by search. The tail is now kept as ordinary (listable, drillable,
searchable) threads and excluded at the clustering step instead, by
TOPIC_MIN_MSGS in cluster_threads.py. See docs/threading-design.md.

Deterministic given the vectors. No API. **Precondition:** run on fresh
day-window threads (thread.py) with vectors (embed_threads.py). Re-pointed/merged
leaders change content, so re-run embed_threads afterwards before clustering.

Merging never crosses chats (leaders are per chat), so ``--chats`` is exact, not
an approximation: A scoped run produces the same threads for those chats as a
full pass would. The precondition guard is scoped the same way: The live sync
path re-cuts only the touched chats to day-windows, and other chats' merged
threads must not block it.

Usage:
    uv run merge_threads.py [--db ...] [--chats CSV] [--tau F] [--window-days N]
                            [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
from collections import defaultdict

import numpy as np

from config import DEFAULT_DB, MERGE_SIM_THRESHOLD, MERGE_WINDOW_DAYS

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("merge_threads")


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n else v


def plan_merges(threads_by_chat, tau: float, window_days: int) -> dict[int, int]:
    """Leader-cluster each chat's threads → {loser_thread_id: winner_thread_id}.

    A leader stays open only while new threads start within ``window_days`` of the
    leader's OWN origin, so a thread's span is capped at the window and a
    perennially-active group can't snowball one leader across months/years (that
    long-range grouping is the *topic* layer's job, not the thread layer's).

    Every candidate is scored against the leader's ORIGIN vector, which never
    moves. See the comment on the merge branch for why that matters.
    """
    window = window_days * 86400
    merges: dict[int, int] = {}
    for _chat, threads in threads_by_chat.items():
        leaders: list[dict] = []  # each: Id, vec(origin, unit), n, origin
        for th in threads:  # already ordered by start_ts
            # Drop leaders whose window has closed. Threads arrive in start order,
            # so a closed leader never reopens.
            leaders = [L for L in leaders if L["origin"] >= th["start_ts"] - window]
            best, best_sim = None, -1.0
            for L in leaders:
                sim = float(np.dot(th["vec"], L["vec"]))
                if sim > best_sim:
                    best, best_sim = L, sim
            if best is not None and best_sim >= tau:
                merges[th["id"]] = best["id"]
                # The leader's vector deliberately does NOT move here. It used to
                # track a running centroid of everything absorbed, which let a
                # leader walk: Each thread only had to match the *current* mean, so
                # a chain of individually-plausible merges carried the leader far
                # from where it started and it ended up matching anything. Measured
                # on the archive (2026-08-26): Days sitting at cosine 0.80 to the
                # opening thread were being absorbed under tau=0.85, and six days of
                # unrelated founder intros landed in one thread. Anchoring to the
                # origin bounds a thread's spread to one ball around its first
                # message instead of an open-ended walk. `n` still accumulates: It
                # is the message count the caller reports, nothing weights a vector.
                best["n"] += th["n"]
            else:
                leaders.append(dict(id=th["id"], vec=th["vec"], n=th["n"],
                                    origin=th["start_ts"]))
    return merges


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None,
                    help="comma-separated chat_ids to merge ONLY (scoped live-sync "
                         "mode, mirrors thread.py --chats). Omit for all in-scope.")
    ap.add_argument("--tau", type=float, default=MERGE_SIM_THRESHOLD,
                    help="cosine merge threshold (default %(default)s)")
    ap.add_argument("--window-days", type=int, default=MERGE_WINDOW_DAYS,
                    help="open-leader window (default %(default)s)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change, then exit")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    chat_ids = None
    chat_filter = ""
    params: list = []
    if args.chats is not None:
        chat_ids = [s.strip() for s in args.chats.split(",") if s.strip()]
        chat_filter = f"AND t.chat_id IN ({','.join('?' * len(chat_ids))})"
        params = chat_ids

    already = conn.execute(
        f"SELECT COUNT(*) FROM threads t WHERE t.method = 'merged' {chat_filter}",
        params).fetchone()[0]
    if already:
        logger.error("%d threads already merged: Run thread.py + embed_threads.py "
                     "first to reset to day-windows, then merge", already)
        return 1

    rows = conn.execute(f"""
        SELECT t.thread_id, t.chat_id, t.start_ts, t.last_active_ts, t.n_msgs, e.vector
        FROM threads t
        JOIN thread_embeddings e ON e.thread_id = t.thread_id
        JOIN chats c ON c.chat_id = t.chat_id
        WHERE c.in_scope = 1 {chat_filter}
        ORDER BY t.chat_id, t.start_ts, t.thread_id
    """, params).fetchall()

    by_chat = defaultdict(list)
    for tid, chat_id, start_ts, last_active, n_msgs, vec in rows:
        by_chat[chat_id].append(dict(
            id=tid, start_ts=start_ts or 0, last_active=last_active or 0,
            n=n_msgs or 1, vec=_unit(np.frombuffer(vec, dtype="<f4"))))

    merges = plan_merges(by_chat, args.tau, args.window_days)
    winners = set(merges.values())
    logger.info("%d threads with vectors across %d chats → %d merges into %d leaders",
                len(rows), len(by_chat), len(merges), len(winners))

    if args.dry_run or not merges:
        if not merges:
            logger.info("nothing to do")
        return 0

    # Apply merges: Re-point messages, refresh leader rows, drop loser rows.
    losers = list(merges)
    conn.executemany("UPDATE messages SET thread_id = ? WHERE thread_id = ?",
                     [(w, l) for l, w in merges.items()])
    for w in winners:
        mn, mx, cnt = conn.execute(
            "SELECT MIN(ts), MAX(ts), COUNT(*) FROM messages WHERE thread_id = ?",
            (w,)).fetchone()
        conn.execute(
            """UPDATE threads SET start_ts=?, end_ts=?, last_active_ts=?, n_msgs=?,
               method='merged' WHERE thread_id=?""",
            (int(mn), int(mx), int(mx), cnt, w))
    conn.executemany("DELETE FROM thread_embeddings WHERE thread_id = ?",
                     [(l,) for l in losers])
    conn.executemany("DELETE FROM thread_topics WHERE thread_id = ?",
                     [(l,) for l in losers])
    conn.executemany("DELETE FROM threads WHERE thread_id = ?", [(l,) for l in losers])
    conn.commit()

    n_threads = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
    n_grouped = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE thread_id IS NOT NULL").fetchone()[0]
    conn.close()
    logger.info("merged %d loser threads into %d leaders", len(losers), len(winners))
    logger.info("now %d threads, %d messages grouped", n_threads, n_grouped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

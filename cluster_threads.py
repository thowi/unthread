#!/usr/bin/env python3
"""Cluster THREAD vectors into cross-chat topics, then label them with Gemini.

Phase B4: The redefined topic layer. Where the first cut clustered 147k
per-message vectors into one flat layer, this clusters the far fewer, far more
meaningful *thread* vectors (embed_threads.py) into topics, and records the
membership in `thread_topics`. Each topic is labeled from a few representative
threads' openers, cached in `llm_artifacts` like cluster.py.

Full recompute for method='thread_kmeans': Existing rows for that method are
cleared and rebuilt, so it coexists with the legacy per-message topics
(method='minibatch_kmeans') until those are retired.

Usage:
    uv run cluster_threads.py [--db ...] [--k N] [--no-label] [--relabel]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sqlite3
import time

import numpy as np

import genai_usage
from config import (
    CLUSTER_MIN_K, CLUSTER_REPRESENTATIVES, DEFAULT_DB, EMBED_DIM,
    GENAI_TIMEOUT_SEC, LABEL_BUDGET_SEC, LABEL_CIRCUIT_TRIP, LABEL_MODEL,
    LABEL_PROMPT_VER, LABEL_RPM, TOPIC_MIN_MSGS, api_key,
)
# Reuse cluster.py's labeling machinery verbatim: Same prompt, cache, budget.
from cluster import _cached_label, _rep_hash, _store_label, label_one
from genai_budget import RunBudget
from rate_limit import RateLimiter

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("cluster_threads")

METHOD = "thread_kmeans"
_BODY = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"


def load_thread_embeddings(conn: sqlite3.Connection) -> tuple[np.ndarray, np.ndarray]:
    """Return (thread_ids[int64], matrix[float32, n×dim]) L2-normalized.

    Restricted to threads whose chat is still in scope: A de-scoped chat keeps its
    threads and their old vectors (scope.py deletes nothing), and clustering those
    into topics would put threads back in front of the user that the app has
    stopped listing everywhere else.

    Also restricted to threads of at least TOPIC_MIN_MSGS messages. A 2-message
    fragment has a vector, but not enough content for that vector to mean anything
    - it lands wherever, drags centroids around and dilutes the labels. This is
    the ONLY place the tail is held back: merge_threads used to delete it outright,
    which cost the user those messages everywhere else too."""
    rows = conn.execute(
        """SELECT te.thread_id, te.vector FROM thread_embeddings te
           JOIN threads t ON t.thread_id = te.thread_id
           JOIN chats c ON c.chat_id = t.chat_id
           WHERE c.in_scope = 1 AND t.n_msgs >= ?
           ORDER BY te.thread_id""", (TOPIC_MIN_MSGS,)).fetchall()
    if not rows:
        return np.empty(0, np.int64), np.empty((0, EMBED_DIM), np.float32)
    ids = np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows))
    mat = np.stack([np.frombuffer(r[1], dtype="<f4") for r in rows]).astype(np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return ids, mat / norms


def choose_k(n: int, override: int | None) -> int:
    if override:
        return max(2, min(override, n))
    return max(CLUSTER_MIN_K, min(int(math.sqrt(n / 2)), n))


def fit(mat: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
    from sklearn.cluster import MiniBatchKMeans
    km = MiniBatchKMeans(n_clusters=k, random_state=0, n_init=3, batch_size=4096)
    labels = km.fit_predict(mat)
    return labels, km.cluster_centers_.astype(np.float32)


def write_clusters(
    conn: sqlite3.Connection, ids: np.ndarray, labels: np.ndarray,
    centroids: np.ndarray, mat: np.ndarray,
) -> dict[int, int]:
    """Replace this method's topics/thread_topics. Return {cluster_idx: topic_id}."""
    conn.execute(
        "DELETE FROM thread_topics WHERE topic_id IN "
        "(SELECT topic_id FROM topics WHERE method = ?)", (METHOD,))
    conn.execute("DELETE FROM topics WHERE method = ?", (METHOD,))

    topic_id_of: dict[int, int] = {}
    for c in sorted(set(int(x) for x in labels)):
        cur = conn.execute(
            "INSERT INTO topics (chat_id, label, summary, method) VALUES (NULL, NULL, NULL, ?)",
            (METHOD,))
        topic_id_of[c] = cur.lastrowid

    sims = np.einsum("ij,ij->i", mat, centroids[labels])  # cosine to own centroid
    conn.executemany(
        "INSERT INTO thread_topics (thread_id, topic_id, score) VALUES (?,?,?)",
        [(int(ids[i]), topic_id_of[int(labels[i])], float(sims[i]))
         for i in range(len(ids))],
    )
    conn.commit()
    return topic_id_of


def representatives(
    conn: sqlite3.Connection, ids: np.ndarray, labels: np.ndarray,
    centroids: np.ndarray, mat: np.ndarray, cluster: int, k: int,
) -> list[str]:
    """Digest of the k threads nearest the centroid: Each thread's summary (if
    any, summarize_threads.py), else its label, else its opening message: The
    richest available one-liner, for the labeler."""
    idx = np.where(labels == cluster)[0]
    if len(idx) == 0:
        return []
    sims = mat[idx] @ centroids[cluster]
    top = idx[np.argsort(-sims)[:k]]
    out: list[str] = []
    for i in top:
        tid = int(ids[i])
        row = conn.execute(
            f"""SELECT COALESCE(t.summary, t.label, (
                    SELECT {_BODY} FROM messages m
                    WHERE m.thread_id = t.thread_id AND {_BODY} IS NOT NULL
                    ORDER BY m.ts, m.msg_id LIMIT 1))
                FROM threads t WHERE t.thread_id = ?""", (tid,)).fetchone()
        if row and row[0]:
            out.append(row[0][:300])
    return out


def label_topics(
    conn: sqlite3.Connection, ids: np.ndarray, labels: np.ndarray,
    centroids: np.ndarray, mat: np.ndarray, topic_id_of: dict[int, int],
    relabel: bool,
) -> None:
    key = api_key()
    if not key:
        logger.warning("no API key: Leaving topic labels NULL")
        return
    from google import genai
    from google.genai import types as _types
    client = genai.Client(
        api_key=key, http_options=_types.HttpOptions(timeout=GENAI_TIMEOUT_SEC * 1000))
    limiter = RateLimiter(rpm=LABEL_RPM)
    budget = RunBudget(LABEL_BUDGET_SEC, LABEL_CIRCUIT_TRIP)

    clusters = sorted(topic_id_of)
    done = cached = 0
    for c in clusters:
        stop = budget.should_stop()
        if stop:
            logger.warning("labeling stopped early (%s): %d topics left",
                           stop, len(clusters) - done)
            break
        reps = representatives(conn, ids, labels, centroids, mat, c, CLUSTER_REPRESENTATIVES)
        if not reps:
            done += 1
            continue
        ih = _rep_hash(reps)
        out = None if relabel else _cached_label(conn, ih)
        if out is not None:
            cached += 1
        else:
            limiter.wait()
            out = label_one(client, reps)
            budget.record(out is not None)
            if out is not None:
                _store_label(conn, ih, out)
        if out is not None:
            conn.execute("UPDATE topics SET label=?, summary=? WHERE topic_id=?",
                         (out["label"], out["summary"], topic_id_of[c]))
        done += 1
        if done % 25 == 0 or done == len(clusters):
            conn.commit()
            logger.info("labeled %d/%d (%d from cache)", done, len(clusters), cached)
    conn.commit()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--k", type=int, default=None, help="number of topics (default: sqrt heuristic)")
    ap.add_argument("--no-label", action="store_true", help="cluster only, skip Gemini labeling")
    ap.add_argument("--relabel", action="store_true", help="ignore label cache, re-call Gemini")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    ids, mat = load_thread_embeddings(conn)
    n = len(ids)
    if n == 0:
        # Distinguish "nothing to cluster yet" from "nothing CLEARS the topic
        # floor", since TOPIC_MIN_MSGS became a clustering filter, a corpus of
        # only small threads lands here with its embeddings perfectly intact, and
        # "run embed_threads.py first" would send you chasing the wrong thing.
        total = conn.execute("SELECT COUNT(*) FROM thread_embeddings").fetchone()[0]
        if total:
            logger.error("no thread reaches TOPIC_MIN_MSGS=%d: %d embedded thread(s) "
                         "are all below the topic floor", TOPIC_MIN_MSGS, total)
        else:
            logger.error("no thread embeddings: Run embed_threads.py first")
        return 1
    k = choose_k(n, args.k)
    logger.info("clustering %d threads into k=%d topics (%s)", n, k, METHOD)

    t0 = time.monotonic()
    labels, centroids = fit(mat, k)
    logger.info("fit done in %.1fs", time.monotonic() - t0)

    topic_id_of = write_clusters(conn, ids, labels, centroids, mat)
    sizes = np.bincount(labels, minlength=k)
    logger.info("wrote %d topics; sizes min/median/max = %d/%d/%d",
                k, int(sizes.min()), int(np.median(sizes)), int(sizes.max()))

    if not args.no_label:
        label_topics(conn, ids, labels, centroids, mat, topic_id_of, args.relabel)
        genai_usage.log_report("cluster_threads-label")

    conn.close()
    logger.info("done -> %s", args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

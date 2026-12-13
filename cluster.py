#!/usr/bin/env python3
"""Cluster message embeddings into cross-chat topics, then label them with Gemini.

DEPRECATED as a standalone step: The per-message `embeddings`/`message_topics`
tables were removed (topics group THREADS now: See cluster_threads.py). This
module is kept only for its shared labeling helpers (`_cached_label`, `_rep_hash`,
`_store_label`, `label_one`), which cluster_threads.py imports. Running its main()
will fail (no `embeddings` table), which is intended.

Pipeline step 3 (after ingest.py + embed.py). Reads the `embeddings` table,
L2-normalizes the vectors, runs MiniBatchKMeans (fast + scales to ~150k×768 with
no extra deps), and writes `topics` + `message_topics`. Each topic then gets a
short label + one-line summary from a cheap Gemini model, cached in
`llm_artifacts` (keyed by the representative-message-set hash, so re-clustering
reuses a label when that cluster is unchanged).

Clustering is a full recompute: Existing rows for this method are cleared and
rebuilt. Labeling is throttled + circuit-broken like the news daily path.

Design note: MiniBatchKMeans gives every message a topic (no noise rejection)
and a fixed k. HDBSCAN+UMAP would reject filler ("ok"/"haha") and auto-pick k,
but needs dim-reduction and is slow in 768-dim: Left as a future quality pass
(topics.method distinguishes them).

Usage:
    uv run cluster.py [--db unthread.db] [--k N] [--no-label] [--relabel]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sqlite3
import sys
import time

import numpy as np

import genai_json
import genai_usage
from config import (
    CLUSTER_METHOD, CLUSTER_MIN_K, CLUSTER_REPRESENTATIVES, DEFAULT_DB,
    EMBED_DIM, GENAI_TIMEOUT_SEC, LABEL_BUDGET_SEC, LABEL_CIRCUIT_TRIP,
    LABEL_MODEL, LABEL_PROMPT_VER, LABEL_RPM, api_key,
)
from genai_budget import RunBudget
from rate_limit import RateLimiter

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("cluster")


# ------------------------------------------------------------------ load + fit --

def load_embeddings(conn: sqlite3.Connection) -> tuple[np.ndarray, np.ndarray]:
    """Return (msg_ids[int64], matrix[float32, n×dim]) L2-normalized."""
    rows = conn.execute("SELECT msg_id, vector FROM embeddings ORDER BY msg_id").fetchall()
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
    """MiniBatchKMeans → (labels[n], centroids[k×dim])."""
    from sklearn.cluster import MiniBatchKMeans
    km = MiniBatchKMeans(n_clusters=k, random_state=0, n_init=3, batch_size=4096)
    labels = km.fit_predict(mat)
    return labels, km.cluster_centers_.astype(np.float32)


# ------------------------------------------------------------------ persist ----

def write_clusters(
    conn: sqlite3.Connection, ids: np.ndarray, labels: np.ndarray,
    centroids: np.ndarray, mat: np.ndarray,
) -> dict[int, int]:
    """Replace this method's topics/message_topics. Return {cluster_idx: topic_id}."""
    conn.execute(
        "DELETE FROM message_topics WHERE topic_id IN "
        "(SELECT topic_id FROM topics WHERE method = ?)", (CLUSTER_METHOD,))
    conn.execute("DELETE FROM topics WHERE method = ?", (CLUSTER_METHOD,))

    topic_id_of: dict[int, int] = {}
    for c in sorted(set(int(x) for x in labels)):
        cur = conn.execute(
            "INSERT INTO topics (chat_id, label, summary, method) VALUES (NULL, NULL, NULL, ?)",
            (CLUSTER_METHOD,))
        topic_id_of[c] = cur.lastrowid

    # score = cosine similarity to the assigned centroid (vectors are normalized).
    sims = np.einsum("ij,ij->i", mat, centroids[labels])
    conn.executemany(
        "INSERT INTO message_topics (msg_id, topic_id, score) VALUES (?,?,?)",
        [(int(ids[i]), topic_id_of[int(labels[i])], float(sims[i]))
         for i in range(len(ids))],
    )
    conn.commit()
    return topic_id_of


def representatives(
    conn: sqlite3.Connection, ids: np.ndarray, labels: np.ndarray,
    centroids: np.ndarray, mat: np.ndarray, cluster: int, k: int,
) -> list[str]:
    """The k messages nearest the centroid, as text (for labeling)."""
    idx = np.where(labels == cluster)[0]
    if len(idx) == 0:
        return []
    sims = mat[idx] @ centroids[cluster]
    top = idx[np.argsort(-sims)[:k]]
    out: list[str] = []
    for i in top:
        row = conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(text),''), NULLIF(TRIM(caption),'')) "
            "FROM messages WHERE msg_id = ?", (int(ids[i]),)).fetchone()
        if row and row[0]:
            out.append(row[0][:300])
    return out


# ------------------------------------------------------------------ labeling ---

def _rep_hash(reps: list[str]) -> str:
    h = hashlib.sha256()
    for r in reps:
        h.update(r.encode()); h.update(b"\x00")
    return h.hexdigest()[:16]


def _cached_label(conn: sqlite3.Connection, input_hash: str) -> dict | None:
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='topic' AND kind='label' "
        "AND model=? AND prompt_ver=? AND input_hash=?",
        (LABEL_MODEL, LABEL_PROMPT_VER, input_hash)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            return None
    return None


def _store_label(conn: sqlite3.Connection, input_hash: str, out: dict) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO llm_artifacts "
        "(scope, scope_id, kind, model, prompt_ver, input_hash, output) "
        "VALUES ('topic', ?, 'label', ?, ?, ?, ?)",
        (input_hash, LABEL_MODEL, LABEL_PROMPT_VER, input_hash, json.dumps(out)))


_PROMPT = (
    "These are representative WhatsApp messages from one cluster. Give a "
    "concise topic label (2-5 words) and a one-sentence summary in Laconic "
    "mood of what this cluster is about. Respond as JSON: "
    '{{"label": "...", "summary": "..."}}.\n\n'
    "Messages:\n{messages}"
)


_SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string"}, "summary": {"type": "string"}},
    "required": ["label", "summary"],
}


def label_one(client, reps: list[str]) -> dict | None:
    """One Gemini call → {label, summary}, or None on failure."""
    from google.genai import types
    prompt = _PROMPT.format(messages="\n".join(f"- {m}" for m in reps))
    try:
        resp = client.models.generate_content(
            model=LABEL_MODEL, contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=_SCHEMA,
                max_output_tokens=500, temperature=0.2),
        )
        try:
            genai_usage.record(LABEL_MODEL, getattr(resp, "usage_metadata", None))
        except Exception:
            pass
        data = genai_json.loads_lenient(resp.text)
        if isinstance(data, dict) and data.get("label"):
            return {"label": str(data["label"])[:80],
                    "summary": str(data.get("summary", ""))[:300]}
    except Exception as e:
        logger.warning("label call failed (%s)", str(e)[:80])
    return None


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


# ------------------------------------------------------------------ main -------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--k", type=int, default=None, help="number of clusters (default: sqrt heuristic)")
    ap.add_argument("--no-label", action="store_true", help="cluster only, skip Gemini labeling")
    ap.add_argument("--relabel", action="store_true", help="ignore label cache, re-call Gemini")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    ids, mat = load_embeddings(conn)
    n = len(ids)
    if n == 0:
        logger.error("no embeddings found: Run embed.py first")
        return 1
    k = choose_k(n, args.k)
    logger.info("clustering %d messages into k=%d topics (%s)", n, k, CLUSTER_METHOD)

    t0 = time.monotonic()
    labels, centroids = fit(mat, k)
    logger.info("fit done in %.1fs", time.monotonic() - t0)

    topic_id_of = write_clusters(conn, ids, labels, centroids, mat)
    sizes = np.bincount(labels, minlength=k)
    logger.info("wrote %d topics; sizes min/median/max = %d/%d/%d",
                k, int(sizes.min()), int(np.median(sizes)), int(sizes.max()))

    if not args.no_label:
        label_topics(conn, ids, labels, centroids, mat, topic_id_of, args.relabel)
        genai_usage.log_report("cluster-label")

    conn.close()
    logger.info("done -> %s", args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

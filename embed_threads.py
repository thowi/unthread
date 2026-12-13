#!/usr/bin/env python3
"""Embed each thread into one Gemini vector (Phase B).

One CLUSTERING vector per *thread* from its concatenated message text: Far
fewer and far more meaningful than the per-message `embeddings` table. These
vectors drive cross-day merge (merge_threads.py) and topic clustering
(cluster_threads.py).

The `thread_embeddings` table IS the cache: A thread is (re-)embedded only when
it has no vector or its content changed (content_hash over the concatenated
text, so a merge that adds messages invalidates the old vector). Re-runs are
cheap and idempotent.

Mirrors embed.py: Gemini-embedding-001, 768-dim, batched, free-tier RPM throttle
vs --paid concurrency, shared retry ladder + genai_usage accounting.

Usage:
    uv run embed_threads.py [--db ...] [--paid] [--concurrency N] [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

import genai_usage
from config import (
    DEFAULT_DB, EMBED_BATCH_SIZE, EMBED_CONCURRENCY, EMBED_DIM as DIM,
    EMBED_MAX_CHARS, EMBED_MODEL as MODEL, EMBED_RPM, GENAI_TIMEOUT_SEC, api_key,
)
from genai_embed import _embed_batch  # shared retry ladder + usage accounting
from rate_limit import RateLimiter

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("embed_threads")

# Message body = text, falling back to caption. Ordered so each thread's text is
# assembled chronologically.
_BODY = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"
# Threads outlive their chat's threading eligibility: scope.py can de-scope a chat
# (an announce-only group, say) without deleting the threads it already built. Those
# rows must not keep drawing paid work, so every selection here joins chats and
# requires in_scope: The same gate thread.py/disentangle/summarize already apply.
_IN_SCOPE = """m.thread_id IN (
    SELECT t.thread_id FROM threads t JOIN chats c ON c.chat_id = t.chat_id
    WHERE c.in_scope = 1)"""
_ROWS_SQL = f"""
    SELECT m.thread_id, {_BODY} AS body
    FROM messages m
    WHERE m.thread_id IS NOT NULL AND {_BODY} IS NOT NULL AND {_IN_SCOPE}
    ORDER BY m.thread_id, m.ts, m.msg_id
"""


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def thread_texts(conn: sqlite3.Connection,
                 chat_ids: list[str] | None = None) -> dict[int, str]:
    """Concatenated (chronological) body text per thread, capped.

    With `chat_ids`, restrict to threads belonging to those chats (the scoped live
    path: An incremental wa-web sync re-embeds only its touched chats' threads,
    not the whole ~8k-thread corpus). Without it, all threads (the refine path)."""
    if chat_ids:
        ph = ",".join("?" * len(chat_ids))
        sql = f"""
            SELECT m.thread_id, {_BODY} AS body
            FROM messages m
            WHERE m.thread_id IN (
                    SELECT t.thread_id FROM threads t JOIN chats c ON c.chat_id = t.chat_id
                    WHERE t.chat_id IN ({ph}) AND c.in_scope = 1)
              AND {_BODY} IS NOT NULL
            ORDER BY m.thread_id, m.ts, m.msg_id
        """
        rows = conn.execute(sql, tuple(chat_ids))
    else:
        rows = conn.execute(_ROWS_SQL)
    parts: dict[int, list[str]] = {}
    for tid, body in rows:
        parts.setdefault(tid, []).append(body)
    return {tid: "\n".join(ps)[:EMBED_MAX_CHARS] for tid, ps in parts.items()}


def store_blob(conn: sqlite3.Connection, thread_id: int, blob: bytes, chash: str) -> None:
    conn.execute(
        """INSERT INTO thread_embeddings (thread_id, model, dim, vector, content_hash)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(thread_id) DO UPDATE SET
             model=excluded.model, dim=excluded.dim, vector=excluded.vector,
             content_hash=excluded.content_hash, embedded_at=datetime('now')""",
        (thread_id, MODEL, DIM, blob, chash),
    )


def cache_put(conn: sqlite3.Connection, chash: str, blob: bytes) -> None:
    """Write a vector through to the content-addressed cache (survives resets)."""
    conn.execute(
        "INSERT OR IGNORE INTO embedding_cache (content_hash, model, dim, vector) "
        "VALUES (?, ?, ?, ?)", (chash, MODEL, DIM, blob))


def store(conn: sqlite3.Connection, thread_id: int, vec: list[float], chash: str) -> None:
    """Persist a freshly embedded vector: To thread_embeddings AND the cache."""
    blob = np.asarray(vec, dtype="<f4").tobytes()  # float32 little-endian
    store_blob(conn, thread_id, blob, chash)
    cache_put(conn, chash, blob)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--limit", type=int, default=None,
                    help="embed at most N pending threads (for a test run)")
    ap.add_argument("--paid", action="store_true",
                    help="no RPM throttle + concurrent workers (paid tier / backfill)")
    ap.add_argument("--concurrency", type=int, default=EMBED_CONCURRENCY,
                    help="worker threads on the --paid path (default %(default)s)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report how many threads are pending, then exit")
    ap.add_argument("--chats", default=None,
                    help="CSV of chat_ids: (re)embed ONLY threads in these chats "
                         "(scoped live path; content-hash gated as usual). Default: all.")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    chat_ids = None
    if args.chats is not None:
        chat_ids = [s.strip() for s in args.chats.split(",") if s.strip()]
    texts = thread_texts(conn, chat_ids)
    if chat_ids is not None:
        logger.info("scoped to %d chat(s): %d thread(s) in scope", len(chat_ids), len(texts))
    existing = dict(conn.execute("SELECT thread_id, content_hash FROM thread_embeddings"))
    # Pending = new threads or ones whose content changed since last embed.
    pending = [(tid, txt, _hash(txt)) for tid, txt in texts.items()
               if existing.get(tid) != _hash(txt)]
    pending.sort()
    if args.limit:
        pending = pending[:args.limit]

    # Content-addressed cache: Recover any pending vector whose text we've embedded
    # before (e.g. a thread that survived a reset with unchanged content) with no
    # API call. Only genuine cache misses go on to Gemini below.
    cache = dict(conn.execute(
        "SELECT content_hash, vector FROM embedding_cache WHERE model=? AND dim=?",
        (MODEL, DIM)))
    from_cache = [(tid, chash) for tid, _txt, chash in pending if chash in cache]
    for tid, chash in from_cache:
        store_blob(conn, tid, cache[chash], chash)
    if from_cache:
        conn.commit()
        logger.info("%d thread(s) recovered from embedding cache (no API)", len(from_cache))
    pending = [(tid, txt, chash) for tid, txt, chash in pending if chash not in cache]

    logger.info("%d threads total, %d need embedding this run", len(texts), len(pending))
    if args.dry_run or not pending:
        return 0

    key = api_key()
    if not key:
        logger.error("no GEMINI_API_KEY/GOOGLE_API_KEY set (check .env)")
        return 1

    from google import genai
    from google.genai import types as _types
    client = genai.Client(
        api_key=key,
        http_options=_types.HttpOptions(timeout=GENAI_TIMEOUT_SEC * 1000),
    )

    batches = [pending[s:s + EMBED_BATCH_SIZE]
               for s in range(0, len(pending), EMBED_BATCH_SIZE)]
    n_batches = len(batches)

    def _texts(batch): return [txt for _, txt, _ in batch]

    done = 0

    def _store_batch(batch, vecs):
        # sqlite writes + commit run only here (main thread): Connection never
        # shared across workers.
        nonlocal done
        for (tid, _txt, chash), v in zip(batch, vecs):
            store(conn, tid, list(v), chash)
        conn.commit()
        done += len(batch)
        logger.info("embedded %d/%d threads", done, len(pending))

    if args.paid:
        workers = max(1, args.concurrency)
        logger.info("embedding %d thread-batch(es) of %d: Paid, %d workers",
                    n_batches, EMBED_BATCH_SIZE, workers)
        noop = RateLimiter(rpm=0)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_embed_batch, client, _texts(b), noop): b for b in batches}
            for fut in as_completed(futs):
                batch = futs[fut]
                try:
                    _store_batch(batch, fut.result())
                except Exception as e:  # one bad batch must not kill the run
                    logger.warning("batch failed (%s): %d threads left for next run",
                                   str(e)[:80], len(batch))
    else:
        limiter = RateLimiter(rpm=EMBED_RPM)
        logger.info("embedding %d thread-batch(es) of %d: Free-tier (≤%d RPM)",
                    n_batches, EMBED_BATCH_SIZE, EMBED_RPM)
        for batch in batches:
            _store_batch(batch, _embed_batch(client, _texts(batch), limiter))

    conn.close()
    genai_usage.log_report("embed_threads")
    logger.info("done: %d thread embeddings written -> %s", done, args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Build the search index: Cut every chat into passages (search.passages) and
embed the ones that are new or changed.

`search_chunks` is the cache. A passage whose text is unchanged keeps its
vector, and since the cut is greedy from each chat's first message, a day of
new messages re-embeds each touched chat's LAST passage and adds new ones.
Nothing else is paid for twice. Passages the cut no longer produces are dropped.

Every chat is indexed, threaded or not: The index is not tied to thread.py's
cut, which is redone every night. Messages newer than the last run are still
found by their words, since the server's FTS side needs no index.

Usage:
    uv run search_index.py [--db PATH] [--chats CSV] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

import genai_usage
import search
import server
from config import (
    DB_BUSY_TIMEOUT_S, DEFAULT_DB, EMBED_BATCH_SIZE, EMBED_CONCURRENCY,
    EMBED_MAX_CHARS, EMBED_MODEL, GENAI_TIMEOUT_SEC, PRICE_PER_1M,
    SEARCH_DOC_TASK, api_key,
)
from genai_embed import _embed_batch
from rate_limit import RateLimiter

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
logger = logging.getLogger("search_index")

_BODY = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"


def chat_rows(conn, chat_id: str) -> list[search.Row]:
    """One chat's messages in time order, with the author's display name."""
    return [tuple(r) for r in conn.execute(
        f"""SELECT m.msg_id, CAST(m.ts AS INTEGER), m.from_me,
                   {server._sender_name_sql()}, {_BODY}
            FROM messages m {server._sender_joins()}
            WHERE m.chat_id = ? AND m.is_meta = 0 AND m.ts IS NOT NULL
            ORDER BY m.ts, m.msg_id""", (chat_id,))]


def plan_chat(conn, chat_id: str):
    """What one chat's index should hold: (first_msg_id, start_ts, end_ts,
    n_msgs, hash, text) per passage with any text in it."""
    name = conn.execute(f"SELECT {server._chat_name_sql('c')} FROM chats c "
                        "WHERE c.chat_id = ?", (chat_id,)).fetchone()
    out = []
    for rows in search.passages(chat_rows(conn, chat_id)):
        if not any(r[4] for r in rows):
            continue
        text = search.render(name[0] if name else None, rows)[:EMBED_MAX_CHARS]
        out.append((rows[0][0], rows[0][1], rows[-1][1], len(rows),
                    search.content_hash(text), text))
    return out


def _blob(vec) -> bytes:
    v = np.asarray(vec, dtype="float32")
    return (v / (np.linalg.norm(v) + 1e-9)).astype("<f2").tobytes()


def _upsert(conn, chat_id, p, blob) -> None:
    first, start, end, n, h, _text = p
    conn.execute(
        """INSERT INTO search_chunks (chat_id, first_msg_id, start_ts, end_ts,
                                      n_msgs, content_hash, vector)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(chat_id, first_msg_id) DO UPDATE SET
             start_ts=excluded.start_ts, end_ts=excluded.end_ts,
             n_msgs=excluded.n_msgs, content_hash=excluded.content_hash,
             vector=excluded.vector, embedded_at=datetime('now')""",
        (chat_id, first, start, end, n, h, blob))


def sync_chat(conn, chat_id: str) -> list:
    """Bring one chat's rows in line with its plan, as far as that needs no
    embedding: Drop passages the cut no longer makes, refresh the spans of
    unchanged ones, reuse a vector whose text was seen before. Returns the
    (chat_id, passage) pairs still to embed."""
    plan = plan_chat(conn, chat_id)
    have = {r[0]: r[1] for r in conn.execute(
        "SELECT first_msg_id, content_hash FROM search_chunks WHERE chat_id = ?",
        (chat_id,))}
    keep = {p[0] for p in plan}
    stale = [f for f in have if f not in keep]
    if stale:
        conn.executemany("DELETE FROM search_chunks WHERE chat_id = ? AND first_msg_id = ?",
                         [(chat_id, f) for f in stale])
    todo = []
    for p in plan:
        first, start, end, n, h, _text = p
        if have.get(first) == h:
            # Same text, but a media message may have joined the end: Spans only.
            conn.execute("UPDATE search_chunks SET start_ts=?, end_ts=?, n_msgs=? "
                         "WHERE chat_id=? AND first_msg_id=? AND "
                         "(start_ts<>? OR end_ts<>? OR n_msgs<>?)",
                         (start, end, n, chat_id, first, start, end, n))
            continue
        row = conn.execute("SELECT vector FROM search_chunks WHERE content_hash = ? "
                           "LIMIT 1", (h,)).fetchone()
        if row:
            _upsert(conn, chat_id, p, row[0])
        else:
            todo.append((chat_id, p))
    conn.commit()
    return todo


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None, help="CSV of chat_ids (default: all)")
    ap.add_argument("--concurrency", type=int, default=EMBED_CONCURRENCY)
    ap.add_argument("--dry-run", action="store_true",
                    help="count and price what would be embedded, write nothing")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=DB_BUSY_TIMEOUT_S)
    if args.chats:
        chat_ids = [c.strip() for c in args.chats.split(",") if c.strip()]
    else:
        chat_ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT chat_id FROM messages WHERE is_meta = 0")]

    if args.dry_run:
        n = chars = 0
        for c in chat_ids:
            have = dict(conn.execute("SELECT first_msg_id, content_hash FROM "
                                     "search_chunks WHERE chat_id = ?", (c,)))
            for p in plan_chat(conn, c):
                if have.get(p[0]) != p[4]:
                    n, chars = n + 1, chars + len(p[5])
        usd = chars / 4 / 1e6 * PRICE_PER_1M[EMBED_MODEL][0]
        logger.info("%d chats: %d passages to embed, %d chars, ~$%.2f",
                    len(chat_ids), n, chars, usd)
        return 0

    todo = []
    for c in chat_ids:
        todo += sync_chat(conn, c)
    logger.info("%d chats synced, %d passages to embed", len(chat_ids), len(todo))
    if not todo:
        return 0

    key = api_key()
    if not key:
        logger.error("no GEMINI_API_KEY/GOOGLE_API_KEY set (check .env)")
        return 1
    from google import genai
    from google.genai import types as _types
    client = genai.Client(api_key=key, http_options=_types.HttpOptions(
        timeout=GENAI_TIMEOUT_SEC * 1000))

    batches = [todo[s:s + EMBED_BATCH_SIZE] for s in range(0, len(todo), EMBED_BATCH_SIZE)]
    noop, done = RateLimiter(rpm=0), 0
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {ex.submit(_embed_batch, client, [p[5] for _c, p in b], noop,
                          SEARCH_DOC_TASK): b for b in batches}
        for fut in as_completed(futs):
            batch = futs[fut]
            try:
                vecs = fut.result()
            except Exception as e:  # one bad batch must not kill the run
                logger.warning("batch failed (%s): %d passages left for next run",
                               str(e)[:80], len(batch))
                continue
            # Writes stay on this thread: The connection is never shared.
            for (chat_id, p), v in zip(batch, vecs):
                _upsert(conn, chat_id, p, _blob(v))
            conn.commit()
            done += len(batch)
            logger.info("embedded %d/%d passages", done, len(todo))

    conn.close()
    genai_usage.log_report("search_index")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

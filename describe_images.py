"""Turn images into text, so threading can place them and search can find them.

Each image gets a short description and the text that is legible on it. Two
readers use them: disentangle.py, to tell which conversation a photo without a
caption belongs to, and search.py, for every image.

There is no CLI. The server calls `candidates()` and `run()` when an image
arrives (server.read_new_media).
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    IMAGE_CONCURRENCY, IMAGE_MAX_AGE_DAYS, IMAGE_MODEL, IMAGE_PROMPT_VER, LABEL_RPM,
)
import llm_provider
from rate_limit import RateLimiter
from transcribe_voice import call_json, media_bytes

logger = logging.getLogger("describe_images")

_PROMPT = """Describe this image from a WhatsApp chat, so that a reader who cannot see it
can tell which conversation it belongs to, and can find it again by searching.
"depicts": What it shows, in English, at most 15 words.
"text": The text on it, verbatim, the most telling part first, at most 150 words,
or "" if there is none.
Do not guess names of people."""

_SCHEMA = {
    "type": "object",
    "properties": {"depicts": {"type": "string"}, "text": {"type": "string"}},
    "required": ["depicts", "text"],
}
# About 3x what 150 words need. Reaching it means the model loops.
_MAX_OUT = 1000


def describe_one(client, image: bytes, mime: str, limiter: RateLimiter) -> dict:
    """Describe one image: `description` and `text`, or `failed` with the reason."""
    from google.genai import types
    part = types.Part.from_bytes(data=image, mime_type=mime)
    data, reason = call_json(client, IMAGE_MODEL, [part, _PROMPT], _SCHEMA,
                             _MAX_OUT, limiter, "describe")
    if data is None:
        return {"failed": reason}
    description = str(data.get("depicts") or "").strip()
    if not description:
        return {"failed": "EMPTY"}
    return {"description": description,
            "text": str(data.get("text") or "").strip() or None}


def candidates(conn: sqlite3.Connection, limit: int) -> list[int]:
    """Images of the last IMAGE_MAX_AGE_DAYS without a description, newest first.

    Only images whose bytes are here count.
    A recorded failure is not offered again."""
    return [r[0] for r in conn.execute(
        """SELECT m.msg_id FROM messages m
           JOIN media_cache mc ON mc.msg_id = m.msg_id
           LEFT JOIN image_descriptions i ON i.msg_id = m.msg_id
           WHERE m.is_media = 1 AND m.media_kind = 'image' AND i.msg_id IS NULL
             AND m.ts >= strftime('%s','now') - ?
           ORDER BY m.ts DESC LIMIT ?""", (IMAGE_MAX_AGE_DAYS * 86400, limit))]


def _known(conn, image_hash: str) -> dict | None:
    """What an identical image was described as, e.g. a flyer sent to two groups."""
    row = conn.execute(
        "SELECT description, text, failed FROM image_descriptions "
        "WHERE image_sha256 = ? AND model = ? AND prompt_ver = ? LIMIT 1",
        (image_hash, IMAGE_MODEL, IMAGE_PROMPT_VER)).fetchone()
    return dict(zip(("description", "text", "failed"), row)) if row else None


def _store(conn, msg_id: int, image_hash: str, d: dict) -> None:
    # The SELECT skips a message that was deleted while its call ran.
    conn.execute(
        "INSERT OR IGNORE INTO image_descriptions "
        "(msg_id, image_sha256, description, text, failed, model, prompt_ver) "
        "SELECT msg_id, ?, ?, ?, ?, ?, ? FROM messages WHERE msg_id = ?",
        (image_hash, d.get("description"), d.get("text"), d.get("failed"),
         IMAGE_MODEL, IMAGE_PROMPT_VER, msg_id))


def run(conn: sqlite3.Connection, ids: list[int]) -> tuple[int, int]:
    """Describe the images of these messages. Returns (done, failed)."""
    results: list[tuple[int, str, dict]] = []
    misses = []
    for msg_id in ids:
        got = media_bytes(conn, msg_id)
        if got is None:
            continue
        image, mime = got
        h = hashlib.sha256(image).hexdigest()
        known = _known(conn, h)
        if known:
            results.append((msg_id, h, known))
        else:
            misses.append((msg_id, h, image, mime or "image/webp"))

    if misses:
        limiter = RateLimiter(rpm=LABEL_RPM)
        client = llm_provider.make_client(IMAGE_MODEL)
        with ThreadPoolExecutor(max_workers=IMAGE_CONCURRENCY) as pool:
            futs = {pool.submit(describe_one, client, image, mime, limiter): (msg_id, h)
                    for msg_id, h, image, mime in misses}
            for fut in as_completed(futs):
                msg_id, h = futs[fut]
                try:
                    d = fut.result()
                except Exception as e:
                    logger.warning("msg %s failed: %s", msg_id, str(e)[:100])
                    continue
                # Not a verdict on the image: Leave it for the next pass.
                if d.get("failed") != "RETRIES":
                    results.append((msg_id, h, d))

    # One write at the end: Open tabs refetch on every commit, and a transaction
    # held across the calls would block the server's own writes.
    for r in results:
        _store(conn, *r)
    conn.commit()
    failed = sum(bool(d.get("failed")) for _m, _h, d in results)
    logger.info("done: %d described, %d failed", len(results) - failed, failed)
    return len(results) - failed, failed

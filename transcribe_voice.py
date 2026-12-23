#!/usr/bin/env python3
"""Turn voice messages into text, so they can be read instead of listened to.

App feedback #9: "I often don't have the patience or environment to listen to
them." Each voice message gets a verbatim transcript and, when it is long enough
to be worth it, a short summary of the key points.

Both are shaped for reading, not for storage. The transcript comes back as a
list of paragraphs, split where the speaker pauses or moves to a new point, and
the summary as a list of key points. Prompt v1 asked for neither and returned one
block of up to 840 words, which is what a voice message sounds like and not what
anyone wants to read. They are lists in the SCHEMA, not newlines asked for in
prose: See the prompts for what that cost to learn.

Two Gemini calls per message, not one. The first sends the audio and asks only
for a transcript. The second summarizes that TEXT. Asking for both at once was
measured and fails on exactly the messages that need a summary most: The model
judges for itself whether a transcript is "long enough", and a 1450-word one came
back with `summary: null`. Splitting puts the word floor in Python, where it is
exact, and the text-only second call costs a fraction of a cent.

Output is cached in `llm_artifacts` (scope='message', kind='transcript') keyed by
the AUDIO's sha256, not by msg_id. A wa-web message arrives as a negative
placeholder and is later superseded by the phone backfill, which drops that row
and re-ingests the same audio under a positive msg_id. Keyed by msg_id, every
backfill would re-buy a transcript we already have.

Two callers. The server buys a transcript the moment a voice note lands, by
calling `run()` on a worker thread (server.read_new_media). This CLI is the batch
one, for the messages that path never sees: Anything from a phone backfill, and
anything older than the live window.

Usage:
    uv run transcribe_voice.py [--db ...] [--limit N] [--concurrency N]
                               [--dry-run] [--retranscribe] [--retry-failed]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import (
    DEFAULT_DB, LABEL_RPM, MEDIA_CACHE_DIR, MEDIA_ROOT, TRANSCRIBE_CONCURRENCY,
    TRANSCRIBE_MAX_AGE_DAYS, TRANSCRIBE_MODEL, TRANSCRIBE_PROMPT_VER,
    TRANSCRIBE_SUMMARY_MAX_SENTENCES,
    TRANSCRIBE_SUMMARY_MIN_WORDS, TRANSCRIBE_SUMMARY_WORDS_PER_SENTENCE,
    TRANSCRIBE_TOKENS_PER_SEC,
)
import genai_json
import genai_usage
import llm_provider
from rate_limit import RateLimiter

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("transcribe_voice")

# Both outputs are LISTS in the schema, and that is the whole mechanism. Prompt
# v2 asked for the same shapes in prose while the schema still said "string", and
# structured-output mode won: 0 of 24 summaries came back with a second line, and
# paragraph breaks landed on 11 of 42 transcripts with no relation to length (2 of
# the 9 longest got one). Measured again side by side on 2026-09-21, same model,
# same temperature, same text: String field 1 point, array field 4. Do not fold
# either of these back into a string field to save a join.
_TRANSCRIBE_PROMPT = """Transcribe this voice message.

Write it verbatim, in the language spoken, in the speaker's own words. Drop pure
filler ("uh", "um") and keep everything that carries meaning. Punctuate it into
sentences so it can be read.

Return it as a list of paragraphs. Start a new paragraph where the speaker pauses
to think, or moves on to a different point. A paragraph is a few sentences: Do
not leave a minute of speech in one item.

Transcribe only what you hear. If you hear no speech, return an empty list.

Return JSON: {"lang": "<ISO 639-1 code>", "paragraphs": ["<paragraph>", ...]}"""

_TRANSCRIBE_SCHEMA = {
    "type": "object",
    "properties": {
        "lang": {"type": "string"},
        "paragraphs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["lang", "paragraphs"],
}

# Deliberately unlike a thread summary: A voice message is one person talking, so
# there is no issue to state and nothing to conclude. The reader wants to know
# what is in it before spending the minutes.
#
# The points carry no markers, because the app draws them and only when there are
# several. One baked into the text would print inside the bullet it duplicates.
_SUMMARY_PROMPT = """Summarize this voice message for someone deciding whether to
listen to it.

Write {n_sentences} key point(s) in {lang}, in the order they come up. One plain
sentence each. No heading, no conclusion, no "the speaker says".

Return JSON: {{"points": ["<key point>", ...]}}

Transcript:
{text}"""

_SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"points": {"type": "array", "items": {"type": "string"}}},
    "required": ["points"],
}

# Gemini can end a call in a way no retry will fix. RECITATION means it decided
# the audio is recited material and returned nothing at all. MAX_TOKENS here means
# it looped: The budget is already 2.3x what the speech needs, so hitting it is
# not a transcript that ran long. Both are recorded and skipped on the next run.
_TERMINAL = ("RECITATION", "MAX_TOKENS", "SAFETY", "PROHIBITED_CONTENT")

# A marker the model wrote despite being told not to. Cheaper to strip than to
# re-buy the corpus the next time a model release starts adding them again.
_BULLET_RE = re.compile(r"^\s*(?:[-*\u2022\u2013]|\d+[.)])\s+")


def _clean(value) -> list[str]:
    """A list field from the model as clean, non-empty strings, without markers.

    Takes a plain string too, split on its newlines. The schema asks for a list,
    but genai_json salvages a malformed response, so a single blob still has to
    land somewhere sensible rather than becoming one giant paragraph."""
    items = value if isinstance(value, list) else str(value or "").splitlines()
    out = (_BULLET_RE.sub("", str(x)).strip() for x in items)
    return [s for s in out if s]


def media_bytes(conn, msg_id: int) -> tuple[bytes, str | None] | None:
    """One message's media bytes and mime, or None when we hold neither.

    Same order as the server's /api/media: The preview cache first, then the raw
    extracted tree. It is a separate function because that one is async, gated on
    the retention window, and returns a FileResponse. What we read from it
    outlives the bytes, so the age gate must NOT apply here."""
    row = conn.execute(
        "SELECT rel_path, mime FROM media_cache WHERE msg_id = ?", (msg_id,)).fetchone()
    if row is not None:
        p = (MEDIA_CACHE_DIR / row[0]).resolve()
        if p.is_relative_to(MEDIA_CACHE_DIR.resolve()) and p.is_file():
            return p.read_bytes(), row[1]
    row = conn.execute(
        "SELECT m.media_path, m.mime, c.media_base FROM messages m "
        "JOIN chats c ON c.chat_id = m.chat_id WHERE m.msg_id = ?", (msg_id,)).fetchone()
    if row is None or not row[0]:
        return None
    p = (MEDIA_ROOT / f"{row[2] or ''}{row[0]}").resolve()
    if not p.is_relative_to(MEDIA_ROOT.resolve()) or not p.is_file():
        return None
    return p.read_bytes(), row[1]


def duration_of(audio: bytes) -> float:
    """Seconds of audio, read with ffprobe over stdin.

    Only the output budget depends on this, so a failure falls back to the byte
    rate of a WhatsApp voice note (~2 KB/s) rather than failing the message."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", "-"],
            input=audio, capture_output=True, timeout=30).stdout
        return float(out.strip())
    except Exception:
        return len(audio) / 2048.0


def summary_sentences(n_words: int) -> int:
    """How many sentences a transcript of this length earns. "The summary will
    grow with a longer message", from the request."""
    n = max(1, round(n_words / TRANSCRIBE_SUMMARY_WORDS_PER_SENTENCE))
    return min(n, TRANSCRIBE_SUMMARY_MAX_SENTENCES)


def _finish_reason(resp) -> str:
    try:
        return str(resp.candidates[0].finish_reason).rsplit(".", 1)[-1]
    except Exception:
        return ""


def call_json(client, model, contents, schema, max_out, limiter, what):
    """One structured-JSON Gemini call, retried like the rest of the pipeline.

    Returns (data, None) on success, or (None, reason) when the model ended the
    call in a way a retry cannot fix.

    Raises `OutOfCredits` if the account is empty."""
    from google.genai import types
    for attempt in range(4):
        limiter.wait()
        try:
            with llm_provider.credit_watch(model):
                resp = client.models.generate_content(
                    model=model, contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json", response_schema=schema,
                        max_output_tokens=max_out, temperature=0.0))
            try:
                genai_usage.record(model, getattr(resp, "usage_metadata", None))
            except Exception:
                pass
            reason = _finish_reason(resp)
            if reason in _TERMINAL:
                return None, reason
            data = genai_json.loads_lenient(resp.text)
            return (data, None) if isinstance(data, dict) else (None, "MALFORMED")
        except llm_provider.OutOfCredits:
            # Not a verdict on the message: Left unstored, the next run retries it.
            raise
        except Exception as e:
            low = str(e).lower()
            wait = 30 if ("429" in low or "quota" in low) else 2 ** attempt
            logger.warning("%s failed (%s); retry in %ds", what, str(e)[:70], wait)
            time.sleep(wait)
    return None, "RETRIES"


def transcribe_one(client, audio: bytes, mime: str, limiter: RateLimiter) -> dict:
    """Transcribe, then summarize when the transcript earns one.

    Always returns a dict to store: Either a transcript, or `failed` naming why
    there will never be one. A failure is worth recording, because the next run
    would otherwise pay for the same refusal again."""
    from google.genai import types
    max_out = max(600, int(duration_of(audio) * TRANSCRIBE_TOKENS_PER_SEC))
    part = types.Part.from_bytes(data=audio, mime_type=mime)
    data, reason = call_json(client, TRANSCRIBE_MODEL, [part, _TRANSCRIBE_PROMPT],
                             _TRANSCRIBE_SCHEMA, max_out, limiter, "transcribe")
    if data is None:
        return {"failed": reason}
    text = "\n\n".join(_clean(data.get("paragraphs")))
    if not text:
        return {"failed": "NO_SPEECH"}
    lang = str(data.get("lang") or "").strip()[:8] or None
    n_words = len(text.split())
    out = {"lang": lang, "text": text, "n_words": n_words, "summary": None}
    if n_words < TRANSCRIBE_SUMMARY_MIN_WORDS:
        return out
    prompt = _SUMMARY_PROMPT.format(
        n_sentences=summary_sentences(n_words), lang=lang or "the same language",
        text=text)
    sdata, _ = call_json(client, TRANSCRIBE_MODEL, prompt, _SUMMARY_SCHEMA, 1200,
                         limiter, "summarize")
    # A summary that fails is not worth failing the transcript over: The
    # transcript is the feature, the summary is a convenience on top of it.
    # Except without credits: Stored now, it would never get its summary.
    if sdata:
        out["summary"] = "\n".join(_clean(sdata.get("points"))) or None
    return out


def candidates(conn, limit, retranscribe, retry_failed,
               max_age_days=TRANSCRIBE_MAX_AGE_DAYS) -> list[int]:
    """Voice messages that still need a transcript, newest first.

    Newest first because that is what the reader is looking at. A run that is cut
    short has then done the messages that matter.

    Only the last `max_age_days`, unless that is 0. A transcript is for a message
    you have not dealt with yet, so the archive's own history is not worth buying
    on every run.

    A transcript bought under an OLDER TRANSCRIBE_PROMPT_VER counts as missing.
    The shape is half the feature (paragraphs where the speaker pauses, one key
    point per line), so a prompt bump has to reach the messages already on
    screen, and there is no other way in: maint.sh runs this with no flags. The
    cost is bounded the same way as everything else here, by max_age_days.

    A recorded FAILURE is not re-offered, whatever version wrote it. A refusal is
    about the audio, not about the prompt, so a bump would just buy the same
    refusal again. `--retry-failed` is how you ask for those."""
    where = ["m.is_media = 1", "m.media_kind = 'audio'"]
    args: list = []
    if max_age_days:
        where.append(f"m.ts >= strftime('%s','now') - {int(max_age_days) * 86400}")
    if not retranscribe:
        need = ["v.msg_id IS NULL", "(v.failed IS NULL AND v.prompt_ver <> ?)"]
        args.append(TRANSCRIBE_PROMPT_VER)
        if retry_failed:
            need.append("v.failed IS NOT NULL")
        where.append("(" + " OR ".join(need) + ")")
    sql = (f"SELECT m.msg_id FROM messages m "
           f"LEFT JOIN voice_transcripts v ON v.msg_id = m.msg_id "
           f"WHERE {' AND '.join(where)} ORDER BY m.ts DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [r[0] for r in conn.execute(sql, args)]


def _cached(conn, audio_hash: str) -> dict | None:
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='message' AND kind='transcript' "
        "AND model=? AND prompt_ver=? AND input_hash=?",
        (TRANSCRIBE_MODEL, TRANSCRIBE_PROMPT_VER, audio_hash)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def _store(conn, msg_id: int, audio_hash: str, d: dict) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO llm_artifacts "
        "(scope, scope_id, kind, model, prompt_ver, input_hash, output) "
        "VALUES ('message', ?, 'transcript', ?, ?, ?, ?)",
        (audio_hash, TRANSCRIBE_MODEL, TRANSCRIBE_PROMPT_VER, audio_hash,
         json.dumps(d, ensure_ascii=False)))
    conn.execute(
        "INSERT INTO voice_transcripts (msg_id, audio_sha256, lang, text, n_words, "
        "summary, failed, model, prompt_ver) VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(msg_id) DO UPDATE SET audio_sha256=excluded.audio_sha256, "
        "lang=excluded.lang, text=excluded.text, n_words=excluded.n_words, "
        "summary=excluded.summary, failed=excluded.failed, model=excluded.model, "
        "prompt_ver=excluded.prompt_ver",
        (msg_id, audio_hash, d.get("lang"), d.get("text"), d.get("n_words"),
         d.get("summary"), d.get("failed"), TRANSCRIBE_MODEL, TRANSCRIBE_PROMPT_VER))


def run(conn, ids, concurrency: int = TRANSCRIBE_CONCURRENCY,
        retranscribe: bool = False, dry_run: bool = False) -> tuple[int, int]:
    """Transcribe `ids` (message ids), reusing the cache. Returns (done, failed).

    Synchronous and self-contained, so a caller with its own connection can run it
    on a worker thread: server.read_new_media does exactly that when a voice note
    lands, which is what makes a transcript appear without waiting for a batch."""
    # Read the bytes and check the cache on the calling thread: Workers only make
    # the calls, and a message whose audio we no longer hold never becomes a job.
    jobs, no_audio = [], 0
    for msg_id in ids:
        got = media_bytes(conn, msg_id)
        if got is None:
            no_audio += 1
            continue
        audio, mime = got
        h = hashlib.sha256(audio).hexdigest()
        jobs.append((msg_id, audio, mime or "audio/ogg", h,
                     None if retranscribe else _cached(conn, h)))
    if no_audio:
        logger.info("%d have no bytes here (not downloaded, or purged)", no_audio)
    misses = [j for j in jobs if j[4] is None]
    logger.info("%d cached, %d to call", len(jobs) - len(misses), len(misses))
    if dry_run or not jobs:
        return 0, 0

    done = failed = 0

    def apply(msg_id, h, d):
        nonlocal done, failed
        _store(conn, msg_id, h, d)
        done += 1
        failed += bool(d.get("failed"))
        if done % 25 == 0:
            conn.commit()
            logger.info("transcribed %d/%d (%d failed)", done, len(jobs), failed)

    for msg_id, _a, _m, h, cached in jobs:
        if cached is not None:
            apply(msg_id, h, cached)

    if misses:
        limiter = RateLimiter(rpm=LABEL_RPM)
        client = llm_provider.make_client(TRANSCRIBE_MODEL)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = {pool.submit(transcribe_one, client, a, m, limiter): (mid, h)
                    for mid, a, m, h, _c in misses}
            for fut in as_completed(futs):
                msg_id, h = futs[fut]
                try:
                    apply(msg_id, h, fut.result())
                except Exception as e:
                    logger.warning("msg %s failed: %s", msg_id, str(e)[:100])

    conn.commit()
    logger.info("done: %d transcribed, %d failed", done - failed, failed)
    return done - failed, failed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--concurrency", type=int, default=TRANSCRIBE_CONCURRENCY)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retranscribe", action="store_true",
                    help="ignore the LLM cache and pay again")
    ap.add_argument("--retry-failed", action="store_true",
                    help="also retry messages recorded as terminally failed")
    ap.add_argument("--max-age-days", type=int, default=TRANSCRIBE_MAX_AGE_DAYS,
                    help="only messages this recent (0 = no limit)")
    ap.add_argument("--all", action="store_true",
                    help="the whole archive, however old (same as --max-age-days 0)")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    max_age = 0 if args.all else args.max_age_days
    ids = candidates(conn, args.limit, args.retranscribe, args.retry_failed, max_age)
    logger.info("%d voice message(s) to transcribe%s", len(ids),
                f" (last {max_age} days)" if max_age else " (whole archive)")

    run(conn, ids, args.concurrency, args.retranscribe, args.dry_run)
    conn.close()
    genai_usage.log_report("transcribe_voice")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

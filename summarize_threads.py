#!/usr/bin/env python3
"""Give each substantial thread a short gist AND a length-adaptive recap.

A thread card / drill-down reads better with a curated summary than with its raw
first message ("👍", a bare URL, "ok sounds good"). ONE SUMMARY_MODEL call
returns both, as JSON:
  gist: <= SUMMARY_MAX_WORDS one-liner → threads.summary (card + topic labeler)
  recap: A scannable recap as short labeled lines (Issue:/Conclusion:, plus the
           detail labels that carry substance), skipping the chatter
           → threads.summary_long

It also sharpens topic labels: cluster_threads.py feeds each topic's
representative threads' gists (preferred over label/opening message) to the
topic labeler.

The recap's budget GROWS with the thread (_recap_budget). A constant cap gave a
137-message argument the same two lines as a "when?"/"8pm" exchange.

Every in-scope thread gets a summary (SUMMARY_MIN_MSGS defaults to 1): A
consistent card reads better than a mix of summarized and preview-only threads,
and the per-thread cost is a fraction of a cent. Output is cached in
`llm_artifacts` (scope='thread', kind='summary') keyed by the thread's content
hash, so re-runs are free unless the thread's messages changed. Concurrent
workers make the calls. The main thread applies the writes. Run AFTER merge (so
final merged threads are what get summarized) and BEFORE cluster_threads (so the
labeler can use the summaries).

An ARCHIVED thread takes a summary when the cache already holds one, and never
buys one. Re-cutting moves its content hash, so without that split it paid for a
fresh summary on most runs, for a card that is already dealt with.

Usage:
    uv run summarize_threads.py [--db ...] [--concurrency N] [--limit N]
                               [--min-msgs N] [--dry-run] [--resummarize]
                               [--include-archived]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    DEFAULT_DB, LABEL_RPM, SUMMARY_CONCURRENCY,
    SUMMARY_MAX_CHARS, SUMMARY_MAX_WORDS, SUMMARY_MIN_MSGS, SUMMARY_MODEL,
    SUMMARY_PROMPT_VER, SUMMARY_RECAP_MAX_WORDS,
)
import genai_usage
import llm_provider
from rate_limit import RateLimiter
from triage_sql import MSG_ARCHIVED, open_sql

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("summarize_threads")

_BODY = "COALESCE(NULLIF(TRIM(m.text),''), NULLIF(TRIM(m.caption),''), '[media]')"


def _recap_budget(n_msgs: int) -> tuple[int, int, int]:
    """(words, min_lines, max_lines) a thread of this size earns in its recap.

    Grows with sqrt(n): Detail should rise with the conversation, but a thread
    twice as long is not twice as interesting: Most of what a long one adds is
    repetition and chatter. The old constant cap made every thread the same
    length, which read as "the summarizer didn't bother" on the big ones.
    """
    words = min(SUMMARY_RECAP_MAX_WORDS, max(20, round(16 * math.sqrt(n_msgs))))
    lines = min(12, max(2, round(1.2 * math.sqrt(n_msgs))))
    return words, max(2, lines - 3), lines


_PROMPT = (
    "You are summarizing ONE WhatsApp group-chat thread of {n_msgs} messages. "
    "Return JSON with two fields:\n"
    '  "gist": AT MOST {max_words} words, a single plain phrase naming what '
    "the thread is about. Headlinese mood. No preamble, no 'this thread', no "
    "trailing period. E.g. \"Planning Anna's surprise birthday dinner in "
    'Lisbon".\n'
    '  "recap": a scannable recap as SHORT LABELED LINES, one label per line, '
    "separated by \\n. THIS THREAD IS {n_msgs} MESSAGES, SO WRITE {min_lines} "
    "TO {recap_lines} LINES ({recap_words} words or so). A long thread earns "
    "real detail (names, numbers, dates, who wanted what) and a "
    "three-message one earns two lines. Do not pad to reach the budget: say "
    "the substantial things and stop.\n"
    "  The recap opens with Issue and ends with Conclusion:\n"
    "    Issue: the question, request, or topic that prompted the thread. "
    "Prefix with proper type, e.g. Issue/question/etc.\n"
    "    Conclusion: the decision, answer, or outcome, or 'Conclusion: "
    "unresolved' if it never landed on one. Prefix with meaningful type. Omit "
    "this line entirely if the thread was purely social with nothing to "
    "conclude.\n"
    "  Every other line goes between them and carries substance those two do "
    "not. Pick whatever labels fit ('Details:', 'Plan:', 'Options:', "
    "'Prices:', 'Disagreement:', 'Links:', …), AT MOST FOUR DISTINCT ONES, "
    "each on as many consecutive lines as it has separate points to make: a "
    "long thread is a few labels with several points each, not a different "
    "label on every line. Repeat the label verbatim at the start of every line "
    "it covers, and never write a label alone on a line.\n"
    "  Use very concise grammar. Laconic mood. Be factual and to the point: "
    "do NOT narrate the flow of the chat ('started with…', 'later…', "
    "'followed by…'), do NOT retell the small talk. No markdown, no bold, and "
    "never start a line with '-' or '*'.\n"
    "Write both fields in the language the thread is mostly in.\n\n"
    'Reply as JSON: {{"gist": "...", "recap": "..."}}.\n\nThread:\n{body}'
)

_SCHEMA = {
    "type": "object",
    "properties": {"gist": {"type": "string"}, "recap": {"type": "string"}},
    "required": ["gist", "recap"],
}


def candidate_threads(conn: sqlite3.Connection, min_msgs: int,
                      limit: int | None, chats: list[str] | None = None):
    where = ["c.in_scope = 1", "t.n_msgs >= ?"]
    params: list = [min_msgs]
    if chats:  # scoped run (analyze.sh --chats): Only these chats' threads
        where.append(f"t.chat_id IN ({','.join('?' * len(chats))})")
        params.extend(chats)
    sql = f"""
        SELECT t.thread_id
        FROM threads t JOIN chats c ON c.chat_id = t.chat_id
        WHERE {' AND '.join(where)}
        ORDER BY t.n_msgs DESC
        {'LIMIT ' + str(int(limit)) if limit else ''}
    """
    return [r[0] for r in conn.execute(sql, params).fetchall()]


def open_threads(conn: sqlite3.Connection) -> set[int]:
    """The threads still open, not archived. Snoozed ones count as open: They
    come back, and they should read well when they do."""
    return {r[0] for r in conn.execute(
        f"SELECT thread_id FROM threads t "
        f"WHERE {open_sql('thread_id', 't', MSG_ARCHIVED)}")}


def thread_messages(conn: sqlite3.Connection, tid: int):
    return conn.execute(
        f"""SELECT m.from_me, m.sender, {_BODY}
            FROM messages m WHERE m.thread_id = ? ORDER BY m.ts, m.msg_id""",
        (tid,)).fetchall()


def _hash(msgs) -> str:
    h = hashlib.sha256()
    for _fm, _s, body in msgs:
        h.update((body or "").encode()); h.update(b"\x01")
    return h.hexdigest()[:16]


def _render(msgs) -> str:
    lines = []
    for fm, s, body in msgs:
        who = "Me" if fm else (s or "?")
        lines.append(f"[{who}] {(body or '')[:400]}")
    text = "\n".join(lines)
    if len(text) <= SUMMARY_MAX_CHARS:
        return text
    # Over the cap, keep BOTH ends. Cutting only the tail fed the model the
    # opening of a long argument and none of where it landed, which is where
    # "Conclusion: unresolved" on the biggest threads was coming from.
    head = int(SUMMARY_MAX_CHARS * 0.6)
    return (text[:head] + "\n[… middle of the thread omitted …]\n"
            + text[-(SUMMARY_MAX_CHARS - head):])


def _cached(conn, ih):
    """Return the cached (gist, recap) tuple, or None on miss/parse error."""
    # Any model's summary under this prompt counts, the current model's first:
    # A model switch then only reaches threads whose messages changed, instead
    # of re-buying every one. A prompt change still invalidates them all.
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='thread' AND kind='summary' "
        "AND prompt_ver=? AND input_hash=? ORDER BY model = ? DESC, id DESC LIMIT 1",
        (SUMMARY_PROMPT_VER, ih, SUMMARY_MODEL)).fetchone()
    if row:
        try:
            d = json.loads(row[0])
            return d.get("gist"), d.get("recap")
        except Exception:
            return None
    return None


def _store_cache(conn, ih, gist, recap):
    conn.execute(
        "INSERT OR IGNORE INTO llm_artifacts "
        "(scope, scope_id, kind, model, prompt_ver, input_hash, output) "
        "VALUES ('thread', ?, 'summary', ?, ?, ?, ?)",
        (ih, SUMMARY_MODEL, SUMMARY_PROMPT_VER, ih,
         json.dumps({"gist": gist, "recap": recap})))


def summarize_one(client, msgs, limiter: RateLimiter):
    """One SUMMARY_MODEL call → a (gist, recap) tuple, or None on failure."""
    recap_words, min_lines, recap_lines = _recap_budget(len(msgs))
    prompt = _PROMPT.format(
        max_words=SUMMARY_MAX_WORDS, min_lines=min_lines, n_msgs=len(msgs),
        recap_lines=recap_lines, recap_words=recap_words, body=_render(msgs))
    # A reasoning model spends its thinking from the same output budget.
    max_out = 2500 if llm_provider.provider_of(SUMMARY_MODEL) == "gemini" else 16000
    for attempt in range(4):
        limiter.wait()
        try:
            data = llm_provider.generate_json(
                client, SUMMARY_MODEL, prompt, _SCHEMA, max_out, 0.2)
            if not isinstance(data, dict):
                return None
            gist = data.get("gist")
            recap = data.get("recap")
            if gist:
                # Hard-cap the gist to its word budget in case the model overshoots.
                gist = " ".join(str(gist).split()[:SUMMARY_MAX_WORDS]).strip().rstrip(".")
            recap = str(recap).strip() if recap else None
            if gist or recap:
                return gist, recap
            return None
        except llm_provider.OutOfCredits:
            raise
        except Exception as e:
            import time
            low = str(e).lower()
            wait = 30 if ("429" in low or "quota" in low) else 2 ** attempt
            logger.warning("summarize call failed (%s); retry in %ds", str(e)[:70], wait)
            time.sleep(wait)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None,
                    help="comma-separated chat_ids to summarize ONLY (scoped mode, "
                         "mirrors analyze.sh/thread.py --chats). Omit for all in-scope.")
    ap.add_argument("--concurrency", type=int, default=SUMMARY_CONCURRENCY)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--min-msgs", type=int, default=SUMMARY_MIN_MSGS)
    ap.add_argument("--resummarize", action="store_true", help="ignore the LLM cache")
    ap.add_argument("--include-archived", action="store_true",
                    help="also PAY for archived threads the cache doesn't cover "
                         "(off by default: See main)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    chats = None
    if args.chats is not None:
        chats = [c for c in (s.strip() for s in args.chats.split(",")) if c]

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    tids = candidate_threads(conn, args.min_msgs, args.limit, chats)
    logger.info("%d thread(s) >= %d msgs to summarize", len(tids), args.min_msgs)
    if args.dry_run or not tids:
        return 0

    # Pre-load messages + cached summaries on the main thread (no API needed).
    # Workers only make the LLM call for cache misses. Writes stay on the main
    # thread.
    jobs = []  # (tid, msgs, ih, cached_(gist,recap)_or_None)
    for tid in tids:
        msgs = thread_messages(conn, tid)
        ih = _hash(msgs)
        cached = None if args.resummarize else _cached(conn, ih)
        jobs.append((tid, msgs, ih, cached))
    hits = [j for j in jobs if j[3] is not None]
    misses = [j for j in jobs if j[3] is None]

    # An archived thread is dealt with: Take a summary for it when one is free,
    # never buy one. Applied to the MISSES only, so the cache hits above still
    # land on it: The split is about money, not about which threads deserve a
    # summary. It matters because every refine re-cuts threads: A thread that
    # comes out of the cut with different messages has a new content hash, no
    # cache entry, and used to be re-bought on the spot. Four in five in-scope
    # threads are archived, and they were most of the bill.
    #
    # So an archived thread that is re-cut keeps whatever summary it had, or has
    # none until something makes it relevant again: New activity, or an
    # unarchive. Either one makes it open, and the next run summarizes it.
    if misses and not args.include_archived:
        open_ids = open_threads(conn)
        n_before = len(misses)
        misses = [j for j in misses if j[0] in open_ids]
        n_skipped = n_before - len(misses)
        if n_skipped:
            logger.info("skipping %d archived thread(s) with no cached summary "
                        "(--include-archived to buy them)", n_skipped)

    n_new = n_cached = done = 0

    def apply(tid, ih, result, from_cache):
        nonlocal n_new, n_cached, done
        if result is None:
            done += 1
            return
        gist, recap = result
        if not from_cache:
            _store_cache(conn, ih, gist, recap)
            n_new += 1
        else:
            n_cached += 1
        conn.execute(
            "UPDATE threads SET summary=?, summary_long=? WHERE thread_id=?",
            (gist, recap, tid))
        done += 1
        if done % 100 == 0:
            conn.commit()
            logger.info("summarized %d/%d (%d new, %d cached)",
                        done, len(jobs), n_new, n_cached)

    # Apply cache hits first: Free, no API, no key needed. This alone re-applies
    # summaries onto the day-threads that analyze.sh just rebuilt (same content →
    # same hash → cache hit), which is the point of running this in the free pass.
    for tid, _msgs, ih, result in hits:
        apply(tid, ih, result, True)
    # Commit before any paid call and after each result: An open transaction
    # holds the DB write lock, so the server's writes would wait out the LLM.
    conn.commit()

    # Only the misses need the paid API. With no key (e.g. local dev, or a VPS
    # without billing) that's not fatal: The cache hits above are already applied,
    # so leave the misses for a run that has a key (the nightly refine).
    if misses:
        try:
            client = llm_provider.make_client(SUMMARY_MODEL)
        except RuntimeError as e:
            conn.commit()
            logger.warning("%s: Applied %d cached, left %d unsummarized",
                           e, n_cached, len(misses))
            conn.close()
            return 0
        limiter = RateLimiter(rpm=0)  # workers gated by pool size, not RPM
        workers = max(1, args.concurrency)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(summarize_one, client, j[1], limiter): j for j in misses}
            for fut in as_completed(futs):
                tid, _msgs, ih, _ = futs[fut]
                try:
                    result = fut.result()
                except llm_provider.OutOfCredits:
                    # Every later call would fail the same way. Keep what is done.
                    ex.shutdown(cancel_futures=True)
                    break
                except Exception as e:
                    logger.warning("job failed (%s)", str(e)[:70]); result = None
                apply(tid, ih, result, False)
                conn.commit()
    conn.commit()

    genai_usage.log_report("summarize_threads")
    logger.info("done: %d summaries written (%d new, %d cached) -> %s",
                n_new + n_cached, n_new, n_cached, args.db)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

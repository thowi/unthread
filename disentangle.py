#!/usr/bin/env python3
"""Phase C: Split busy day-threads into their parallel conversations with an LLM.

A busy day in a big group interleaves several separate conversations (RSVPs,
travel logistics, a payment request, ...). Day-window threading lumps them into
one thread. This splits them apart. Only BUSY day-threads (>= DISENTANGLE_MIN_MSGS
messages) get an LLM call: Quiet days are already one conversation. Each call
(DISENTANGLE_MODEL, which picks the provider: See llm_provider) assigns every
message to a group. A day that turns out to be
a single conversation is left untouched, otherwise the day-thread is replaced by
one `llm_disentangle` thread per group.

The LLM output is cached in `llm_artifacts` keyed by the day's content hash, so
re-runs (e.g. refine.sh re-threads day-windows first) are free unless the day's
messages changed. Runs BEFORE embed/merge in refine.sh so the finer threads are
what get embedded and stitched across days.

Usage:
    uv run disentangle.py [--db ...] [--chats CSV] [--concurrency N] [--limit N]
                          [--min-msgs N] [--dry-run] [--relabel]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

from config import (
    DEFAULT_DB, DISENTANGLE_CONCURRENCY, DISENTANGLE_MIN_MSGS, DISENTANGLE_MODEL,
    DISENTANGLE_PROMPT_VER, LABEL_RPM, SUMMARY_MAX_WORDS, THREAD_TZ,
)
import genai_usage
import llm_provider
from rate_limit import RateLimiter
from triage_sql import MSG_ARCHIVED

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("disentangle")

_TZ = ZoneInfo(THREAD_TZ)

METHOD = "llm_disentangle"
# A subquery, not a join: The eval scripts put _BODY in queries of their own.
_IMAGE = """(SELECT '[image: ' || i.description
                    || COALESCE(' Text: "' || i.text || '"', '') || ']'
             FROM image_descriptions i WHERE i.msg_id = m.msg_id)"""
_BODY = ("COALESCE(NULLIF(TRIM(m.text),''), NULLIF(TRIM(m.caption),''), "
         f"{_IMAGE}, '[media]')")

# The splitting half of this prompt was tuned against 45 sampled days on
# gpt-5.6-luna. v4 (2026-09-04) chased group COUNT; v5 (2026-09-05) chases
# whether a group holds one exchange. The v5 pass is worth reading twice,
# because the measurement lied:
#
#   - Count metrics (largest-group share, singleton count) ranked a variant
#     first that read WORST. It scored well by shredding a day-long trip
#     coordination into eight status pings. Reading the messages is what caught
#     it. The metrics kept here (coverage, duplicates, failures) are the ones
#     that measure themselves honestly.
#   - "Some messages are part of no exchange at all" is the load-bearing new
#     rule, and it is delicate. Loose wording turns every short message into its
#     own group, so it carries a strict test (nothing prompted it AND nothing
#     answers it) plus the coordination carve-out that follows it.
#   - The photo-dump clause is not a detail. Without it a day of 17 photos
#     became 17 groups: Each photo passes the standalone test on its own.
#
# Scored against 11 checks hand-written from the message text of 8 days
# (a 13-photo dump stays whole, a 65-message argument is not cut, a reply is
# not orphaned into a singleton): v4 passed 3, this passes 9. Four attempts to
# merge in clauses fixing the last 2 each traded them for others (best was
# 8/11), so the prompt stops here.

# The label spec deliberately mirrors summarize_threads' `gist`, down to the
# word cap, because the two land in the SAME slot: A thread's title falls back
# to the label until the summary pass reaches it, and cluster_threads feeds
# whichever exists into topic clustering. Left as "short topic" they diverged on
# all three axes that show: 3.3 words against 5.8, Title Case against sentence
# case, and English labels on German threads (the gist follows the thread's
# language, this did not). The example carries the casing: Spelling it out as
# "sentence case" instead made flash-lite lowercase the first word too.
_PROMPT = (
    "These are messages from one day in a WhatsApp group chat, in order. "
    "Several separate conversations may be interleaved. Assign every message to "
    "the conversation it belongs to (a back-and-forth exchange on one topic is "
    "one conversation). Reply with JSON: {{\"groups\": [{{\"label\": \"...\", "
    "\"messages\": [message numbers]}}]}}, where label is AT MOST {max_words} "
    "words, a single plain phrase naming what that conversation is about, in "
    "the language it is mostly in. Headlinese mood. No preamble, no trailing "
    "period. E.g. \"Planning Anna's surprise birthday dinner in Lisbon\". Every "
    "message number 1..{n} must appear in exactly one group. The goal is groups "
    "that each hold one coherent exchange. Never put unrelated messages in the "
    "same group, and never merge two conversations because they share a broad "
    "theme. Some messages are part of no exchange at all: Nothing before them "
    "prompted them and nothing after them responds. A forwarded link nobody "
    "picks up, a lone photo, an announcement that draws no reply. Put each of "
    "those in a group by itself. That is the right answer for them, not a "
    "fallback. A run of messages one person sends in one go is a single group, "
    "not one group per message: Someone posting twelve photos in a row shared "
    "one thing, not twelve. Apply this test strictly: A short message is still "
    "part of a conversation if it answers a question, reports back to a running "
    "plan, or gets answered later. People coordinating through a day (where "
    "they are, when they are leaving, who is joining) are one conversation, not "
    "a message each. Two things to watch for. A conversation can go quiet for "
    "hours and pick up again later the same day: Those messages belong to it, "
    "not to whatever was being discussed in between. And a long thread often "
    "drifts into a different question (practical advice becoming an argument "
    "about rules, say): Where it has genuinely changed subject, that is a "
    "second conversation. Do not split a single continuous argument just "
    "because it is long. As a rough calibration, a day of this size usually "
    "holds about one conversation per 25 messages, plus whatever standalone "
    "messages there are: Follow what the messages actually say, but do not stop "
    "at two or three groups on a long day. Return a single group only if the "
    "day really was one exchange."
    "\n\nMessages:\n{body}"
)

# No maxItems on `groups`, unlike the term expansion in interests.py: The output
# length is pinned by the input (every message number appears exactly once), so a
# cap would silently drop conversations rather than bound a rambling model.
# max_output_tokens is what bounds the damage here.
_SCHEMA = {
    "type": "object",
    "properties": {"groups": {"type": "array", "items": {
        "type": "object",
        "properties": {"label": {"type": "string"},
                       "messages": {"type": "array", "items": {"type": "integer"}}},
        "required": ["label", "messages"],
    }}},
    "required": ["groups"],
}


def busy_days(conn: sqlite3.Connection, min_msgs: int, limit: int | None,
              chat_ids: list[str] | None = None):
    chat_filter = ""
    params: list = [min_msgs]
    if chat_ids is not None:
        chat_filter = f"AND t.chat_id IN ({','.join('?' * len(chat_ids))})"
        params += chat_ids
    sql = f"""
        SELECT t.thread_id, t.chat_id
        FROM threads t JOIN chats c ON c.chat_id = t.chat_id
        WHERE c.in_scope = 1 AND t.method = 'daywindow' AND t.n_msgs >= ?
        {chat_filter}
        ORDER BY t.n_msgs DESC
        {'LIMIT ' + str(int(limit)) if limit else ''}
    """
    return conn.execute(sql, params).fetchall()


def thread_messages(conn: sqlite3.Connection, tid: int):
    """(msg_id, from_me, sender, body, ts, key_id, reply_key_id), oldest first.

    The last three exist for _render. apply_split only ever reads field 0, so
    fields are appended here rather than inserted."""
    return conn.execute(
        f"""SELECT m.msg_id, m.from_me, m.sender, {_BODY}, m.ts, m.key_id,
                   m.reply_key_id
            FROM messages m WHERE m.thread_id = ? ORDER BY m.ts, m.msg_id""",
        (tid,)).fetchall()


def _hash(msgs) -> str:
    h = hashlib.sha256()
    for mid, _fm, _s, body, ts, _k, reply in msgs:
        h.update(str(mid).encode()); h.update(b"\x00")
        h.update((body or "").encode()); h.update(b"\x01")
        # ts and the reply edge are rendered now, so a day whose text is
        # unchanged but whose timing or quoting moved must re-call.
        h.update(str(int(ts or 0)).encode()); h.update(b"\x02")
        h.update((reply or "").encode()); h.update(b"\x03")
    return h.hexdigest()[:16]


# Below this, consecutive messages read as one exchange, so a marker would be
# noise on every line of a busy hour.
_GAP_MARKER_S = 1800


def _elapsed(sec: int) -> str:
    h, m = sec // 3600, (sec % 3600) // 60
    return f"{h}h {m}m" if h else f"{m}m"


def _render(msgs) -> str:
    """One numbered line per message, with the structure the model cannot infer
    from text: The clock, how long the silences are, and who answers whom.

    Measured 2026-08-31 over 40 busy days: This render alone halves the rate at
    which the model tears a reply pair apart (18% -> 9%), and lifts the share of
    its cuts that land on a real silence from 38% to 43%. It is the DATA that
    does the work. An arm that also rewrote the prompt to explain these fields
    gained one further point and collapsed three feed days into a single group,
    so the prompt is deliberately left alone.

    Elapsed time is stated outright rather than left to be read off two clocks.
    The day is cut at 04:00, so 17% of busy days run past midnight, where
    "23:50" followed by "01:10" otherwise looks like time going backwards.
    """
    pos = {k: i + 1 for i, (_m, _f, _s, _b, _t, k, _r) in enumerate(msgs) if k}
    lines: list[str] = []
    prev = None
    for i, (_mid, fm, s, body, ts, _key, reply) in enumerate(msgs, 1):
        ts = int(ts or 0)
        if prev is not None and ts - prev >= _GAP_MARKER_S:
            lines.append(f"   -- {_elapsed(ts - prev)} later --")
        clock = datetime.fromtimestamp(ts, _TZ).strftime("%H:%M")
        who = "Me" if fm else (s or "?")
        ref = f" (re: {pos[reply]})" if reply in pos else ""
        lines.append(f"{i}. {clock} [{who}]{ref} {(body or '')[:200]}")
        prev = ts
    return "\n".join(lines)


def _cached_any(conn, ih):
    """The newest split ever computed for this day, whatever model or prompt
    version produced it. What --archived-from-cache falls back to."""
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='day' AND kind='disentangle' "
        "AND input_hash=? ORDER BY id DESC LIMIT 1", (ih,)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            return None
    return None


def archived_threads(conn) -> set[int]:
    """Thread ids whose every message is marked done. A re-pass can leave these
    on the split they already have: They are out of every listing, and re-cutting
    history is most of the bill."""
    return {r[0] for r in conn.execute(
        f"""SELECT m.thread_id FROM messages m
            WHERE m.thread_id IS NOT NULL
            GROUP BY m.thread_id
            HAVING sum(CASE WHEN {MSG_ARCHIVED} THEN 0 ELSE 1 END) = 0""")}


def _cached(conn, ih):
    # Any model's cut under this prompt counts, the current model's first: A
    # model switch then only reaches days whose messages changed, instead of
    # re-buying every open day. A prompt change still invalidates them all.
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='day' AND kind='disentangle' "
        "AND prompt_ver=? AND input_hash=? ORDER BY model = ? DESC, id DESC LIMIT 1",
        (DISENTANGLE_PROMPT_VER, ih, DISENTANGLE_MODEL)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            return None
    return None


def _store_cache(conn, ih, groups):
    conn.execute(
        "INSERT OR IGNORE INTO llm_artifacts "
        "(scope, scope_id, kind, model, prompt_ver, input_hash, output) "
        "VALUES ('day', ?, 'disentangle', ?, ?, ?, ?)",
        (ih, DISENTANGLE_MODEL, DISENTANGLE_PROMPT_VER, ih, json.dumps(groups)))


# The output budget lives in disentangle_one, per model: 8000 is comfortable for
# Gemini, whose whole output is the JSON, but a reasoning model spends most of
# the budget thinking before it writes any (measured on gpt-5.6-luna: ~90% of
# the output tokens were reasoning), and too small a cap there truncates the
# answer into what reads as a failed call. A cap costs nothing unused.


def _well_formed(groups):
    """Keep only groups shaped `{label, messages:[int]}`, or None if none are.

    A provider can hand back the right answer in the wrong wrapping: Claude
    sometimes serializes the array into a string (llm_provider._unstringify
    unwraps what it can), and any model can emit a stray entry. apply_split
    would raise deep in the loop on one of those, failing a whole run over a
    single bad day, so the shape is enforced at the seam instead."""
    if not isinstance(groups, list):
        return None
    out = [g for g in groups
           if isinstance(g, dict) and isinstance(g.get("messages"), list)]
    if len(out) != len(groups):
        logger.warning("dropped %d malformed group(s)", len(groups) - len(out))
    return out or None


def disentangle_one(client, msgs, limiter: RateLimiter, model: str | None = None,
                    template: str | None = None):
    """One LLM call → list of {label, messages:[1-based nums]}. None on failure.

    `model` overrides DISENTANGLE_MODEL, which is what eval_disentangle.py runs
    the same prompt through several models with. `template` overrides the
    prompt the same way, for eval_checks.py to score a draft before it ships."""
    model = model or DISENTANGLE_MODEL
    max_out = 8000 if llm_provider.provider_of(model) == "gemini" else 24000
    prompt = (template or _PROMPT).format(n=len(msgs), max_words=SUMMARY_MAX_WORDS,
                                          body=_render(msgs))
    for attempt in range(4):
        limiter.wait()
        try:
            data = llm_provider.generate_json(
                client, model, prompt, _SCHEMA,
                max_output_tokens=max_out, temperature=0.1)
            groups = data.get("groups") if isinstance(data, dict) else None
            groups = _well_formed(groups)
            if groups:
                return groups
            return None
        except llm_provider.OutOfCredits:
            raise
        except Exception as e:
            import time
            low = str(e).lower()
            wait = 30 if ("429" in low or "quota" in low) else 2 ** attempt
            logger.warning("disentangle call failed (%s); retry in %ds", str(e)[:70], wait)
            time.sleep(wait)
    return None


def _stable_key(chat_id: str, earliest_msg_id: int) -> str:
    return hashlib.sha256(f"{chat_id}|{earliest_msg_id}".encode()).hexdigest()[:16]


def apply_split(conn, tid: int, chat_id: str, msgs, groups) -> int:
    """Replace day-thread `tid` with one llm_disentangle thread per group. Returns
    the number of new threads (0 = left as-is because it's a single conversation)."""
    n = len(msgs)
    mid_of = {i + 1: msgs[i][0] for i in range(n)}  # 1-based num → msg_id
    ts_of = {}  # msg_id → order index (for earliest)
    for idx, (mid, *_rest) in enumerate(msgs):
        ts_of[mid] = idx

    # Build group → [msg_id], validating coverage. Unlisted messages fall into an
    # "other" bucket: Kept as its own thread, just held out of topic clustering
    # if it stays under TOPIC_MIN_MSGS.
    assigned: dict[int, str] = {}
    labels: dict[str, str] = {}
    for gi, g in enumerate(groups):
        lbl = str(g.get("label") or f"group {gi+1}")[:80]
        labels[str(gi)] = lbl
        for num in g.get("messages", []):
            if isinstance(num, int) and num in mid_of:
                assigned.setdefault(mid_of[num], str(gi))
    leftover = [msgs[i][0] for i in range(n) if msgs[i][0] not in assigned]
    if leftover:
        labels["other"] = "other"
        for mid in leftover:
            assigned[mid] = "other"

    groups_present = {g for g in assigned.values()}
    if len(groups_present) <= 1:
        return 0  # genuinely one conversation: Leave the day-thread untouched

    by_group: dict[str, list[int]] = {}
    for mid, g in assigned.items():
        by_group.setdefault(g, []).append(mid)

    # The group containing the day's earliest message has the same stable_key as
    # the original day-thread, so its upsert repurposes that very row (new_tid ==
    # tid). Track new ids so we don't then delete a thread its own messages point
    # at. Its stale vector/topic still get cleared below and re-derived.
    new_tids: set[int] = set()
    for g, mids in by_group.items():
        mids.sort(key=lambda m: ts_of[m])
        earliest = mids[0]
        key = _stable_key(chat_id, earliest)
        tss = [conn.execute("SELECT ts FROM messages WHERE msg_id=?", (m,)).fetchone()[0]
               for m in mids]
        start, end = int(min(tss)), int(max(tss))
        new_tid = conn.execute(
            """INSERT INTO threads
                 (stable_key, chat_id, label, start_ts, end_ts, last_active_ts,
                  n_msgs, method)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(stable_key) DO UPDATE SET
                 label=excluded.label, start_ts=excluded.start_ts,
                 end_ts=excluded.end_ts, last_active_ts=excluded.last_active_ts,
                 n_msgs=excluded.n_msgs, method=excluded.method
               RETURNING thread_id""",
            (key, chat_id, labels.get(g), start, end, end, len(mids), METHOD),
        ).fetchone()[0]
        new_tids.add(new_tid)
        conn.executemany("UPDATE messages SET thread_id=? WHERE msg_id=?",
                         [(new_tid, m) for m in mids])

    # Clear the original's stale enrichment (FKs aren't ON DELETE CASCADE), and
    # drop the row unless it was repurposed as one of the groups.
    conn.execute("DELETE FROM thread_embeddings WHERE thread_id=?", (tid,))
    conn.execute("DELETE FROM thread_topics WHERE thread_id=?", (tid,))
    if tid not in new_tids:
        conn.execute("DELETE FROM threads WHERE thread_id=?", (tid,))
    return len(by_group)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--chats", default=None,
                    help="comma-separated chat_ids to disentangle ONLY (scoped "
                         "live-sync mode, mirrors thread.py --chats). Omit for "
                         "all in-scope.")
    ap.add_argument("--concurrency", type=int, default=DISENTANGLE_CONCURRENCY)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--min-msgs", type=int, default=DISENTANGLE_MIN_MSGS)
    ap.add_argument("--relabel", action="store_true", help="ignore the LLM cache")
    ap.add_argument("--archived-from-cache", action="store_true",
                    help="days whose messages are all done keep whatever split "
                         "they already have, instead of being re-called")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    chat_ids = None
    if args.chats is not None:
        chat_ids = [s.strip() for s in args.chats.split(",") if s.strip()]
    days = busy_days(conn, args.min_msgs, args.limit, chat_ids)
    logger.info("%d busy day-threads (>=%d msgs) to disentangle", len(days), args.min_msgs)
    if args.dry_run or not days:
        return 0

    try:
        client = llm_provider.make_client(DISENTANGLE_MODEL)
    except RuntimeError as e:
        logger.error("%s", e)
        return 1

    # Pre-load messages + cached groups on the main thread. Workers only make the
    # LLM call for cache misses. Splits are applied on the main thread.
    limiter = RateLimiter(rpm=0)  # workers are gated by the pool size, not RPM
    # A prompt change invalidates every cached day, and ~80% of them are
    # history nobody will open again. Those keep their existing split for free.
    # A day with no cached split at all is left whole rather than paid for: It is
    # archived, so a lumped thread costs nothing anyone sees.
    spare = archived_threads(conn) if args.archived_from_cache else set()
    n_spared = n_left_whole = 0
    jobs = []  # (tid, chat_id, msgs, ih, cached_groups_or_None)
    for tid, chat_id in days:
        msgs = thread_messages(conn, tid)
        ih = _hash(msgs)
        cached = None if args.relabel else _cached(conn, ih)
        if cached is None and tid in spare:
            cached = _cached_any(conn, ih)
            if cached is None:
                n_left_whole += 1
                continue
            n_spared += 1
        jobs.append((tid, chat_id, msgs, ih, cached))
    if spare:
        logger.info("archived: %d days kept an older split, %d left whole",
                    n_spared, n_left_whole)

    n_split = n_threads = n_single = n_cached = done = 0

    def apply(tid, chat_id, msgs, ih, groups, from_cache):
        nonlocal n_split, n_threads, n_single, n_cached, done
        if not from_cache and groups is not None:
            _store_cache(conn, ih, groups)
        if groups is None:
            done += 1
            return
        made = apply_split(conn, tid, chat_id, msgs, groups)
        if made:
            n_split += 1; n_threads += made
        else:
            n_single += 1
        if from_cache:
            n_cached += 1
        done += 1
        if done % 100 == 0:
            conn.commit()
            logger.info("processed %d/%d (%d split, %d single, %d cached)",
                        done, len(jobs), n_split, n_single, n_cached)

    hits = [j for j in jobs if j[4] is not None]
    misses = [j for j in jobs if j[4] is None]
    for tid, chat_id, msgs, ih, groups in hits:  # cached → no API, apply directly
        apply(tid, chat_id, msgs, ih, groups, True)
    # Commit before any paid call and after each result: An open transaction
    # holds the DB write lock, so the server's writes would wait out the LLM.
    conn.commit()

    workers = max(1, args.concurrency)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(disentangle_one, client, j[2], limiter): j for j in misses}
        for fut in as_completed(futs):
            tid, chat_id, msgs, ih, _ = futs[fut]
            try:
                groups = fut.result()
            except llm_provider.OutOfCredits:
                # Every later call would fail the same way. Keep what is done.
                ex.shutdown(cancel_futures=True)
                break
            except Exception as e:
                logger.warning("job failed (%s)", str(e)[:70]); groups = None
            apply(tid, chat_id, msgs, ih, groups, False)
            conn.commit()
    conn.commit()

    genai_usage.log_report("disentangle")
    logger.info("done: %d days split into %d threads, %d single, %d cached -> %s",
                n_split, n_threads, n_single, n_cached, args.db)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Interests: Track a subject across the WHOLE archive, not just threaded chats.

Topics only see threads, and threads only exist for in-scope group chats: About
13% of the corpus. Measured against real interests, most messages worth
catching sit in the other 87%. So an interest matches MESSAGES, and it works
like this:

  1. recall: FTS over LLM-EXPANDED terms, not the prose verbatim. messages_fts
     is `unicode61` with no stemmer, so it cannot bridge Wohnung/Wohnungen and
     cannot bridge languages at all. Expansion is also the tuning surface: The
     term list is readable and editable, unlike a similarity threshold.
  2. judge: A cheap model reads each candidate against the interest's PROSE and
     returns a verdict plus a one-line reason. This is what separates
     Claude-the-model from Claude-the-name (208 raw FTS hits), and what enforces
     intent: "apartment OFFERS", not every mention of a flat.
  3. show: The web app renders hits with surrounding context (PR2).

Verdicts are cached per (interest, msg, interest version), REJECTS included, so a
re-run costs nothing for messages already seen. See a private design note.

Usage:
    uv run interests.py --list
    uv run interests.py --add "Northwind" --describe "questions or inquiries
                              about Northwind, the company I work at"
    uv run interests.py --run [--interest N] [--dry-run]
    uv run interests.py --show N [--limit 20]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3
import sys
from collections import Counter

import genai_usage
import llm_provider
from config import (
    DEFAULT_DB, GENAI_TIMEOUT_SEC, INTEREST_BUDGET_SEC, INTEREST_CIRCUIT_TRIP,
    INTEREST_JUDGE_BATCH, INTEREST_MAX_CANDIDATES, INTEREST_MAX_TERMS,
    INTEREST_MODEL, INTEREST_REJUDGE_BUDGET_SEC, LABEL_RPM, api_key,
)
from genai_budget import RunBudget
from genai_json import loads_lenient
from languages import corpus_languages
from rate_limit import RateLimiter

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("interests")

_BODY = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"


def body_hash(body: str) -> str:
    """Content hash of a message body, so an edit invalidates its verdict."""
    return hashlib.sha256(body.encode()).hexdigest()[:16]


# ------------------------------------------------------------------ expansion --

def _title(interest) -> str:
    """What to call this interest in a prompt. `label` is nullable: It is
    generated from the prose and absent until that call succeeds (decision 28),
    and "Interest: None" is worse than saying the whole thing twice."""
    return interest["label"] or interest["description"] or ""


_EXPAND_PROMPT = (
    "You are building a full-text search query for a personal WhatsApp archive. "
    "{languages}\n\n"
    "Interest: {label}\n"
    "Description: {description}\n\n"
    "List the words people would ACTUALLY TYPE in a chat message about this. "
    "Give the word in EVERY language above that people use for it: the archive is "
    "mixed, so a list in the majority language alone misses the rest of it "
    "entirely. Cover formal and colloquial, common misspellings, and brand or "
    "proper nouns. Suffix a term with * to match a prefix (roast* matches "
    "roasting and roasters), which is also how compounds are caught in languages "
    "that build them. The * goes at the END of a term and nowhere else.\n\n"
    "Every term is an OR in a search over {n_messages} personal messages, so one loose "
    "term buries the interest in noise. Before you keep a term, ask: would a "
    "message containing this word, and nothing else from my list, plausibly be "
    "about this interest? If not, drop it. In particular:\n"
    "- No generic vocabulary, even when topical. For salaries, 'Gehalt' yes, "
    "'Geld'/'Kohle'/'money'/'pay' no: they are everyday words about splitting "
    "bills.\n"
    "- Stay on the interest, not its subject area. For SpaceX, 'Starship' and "
    "'Falcon' yes, 'NASA'/'Mars'/'rocket'/'satellite' no: those are spaceflight "
    "at large.\n"
    "- No names of rivals or neighbours. For Cursor, 'Copilot' is a different "
    "product.\n"
    "- One prefix, not its family. Where several words share a stem, give the "
    "stem once with * (Röst* covers Rösterei, Röster, rösten) and never list the "
    "members.\n"
    "- Single words, not phrases. A term matches only where its words stand side "
    "by side, so 'SpaceX launch' finds nothing 'SpaceX' misses.\n"
    "Stop when the next term would be weaker than the ones you already have. "
    "{max_terms} is a ceiling, not a target: a sharp product name is covered by "
    "two or three terms, a broad everyday topic needs a dozen.\n\n"
    'Respond as JSON: {{"terms": ["...", "..."]}}'
)


def _corpus_size(conn: sqlite3.Connection) -> str:
    """How many messages a term is OR'd over, rounded for the prompt.

    The number is there to convey scale: "one loose term buries the interest",
    so it is rounded, and derived rather than written down: The literal it
    replaces said 300k and was already stale."""
    n = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE is_meta = 0").fetchone()[0]
    return f"{round(n / 1000)}k" if n >= 1000 else str(n)


def _one_trailing_star(term: str) -> str:
    """Move a misplaced `*` to the end, where FTS5 is the only place it means
    anything. The model writes the stem it had in mind mid-word: `Gehalt*serhöhung`,
    `Gehalts*verhandlung`, and every one of those matched nothing at all,
    because `*` inside a quoted term is a literal asterisk."""
    star = "*" in term
    return term.replace("*", "").strip() + ("*" if star else "")


# Below this a stem is too short to collapse a family on: `job` would swallow
# `jobsuche` and start matching every word beginning "job".
_MIN_STEM = 4


def _collapse_families(terms: list[str]) -> list[str]:
    """Turn an enumerated compound family into the one prefix that covers it.

    Given `Kaffee` alongside `Kaffeebohnen`, `Kaffeehaus`, `Kaffeemaschine` and
    six more, FTS wants `Kaffee*` and one slot, not ten slots that between them
    match less. The prompt asks for exactly this and the model does it anyway,
    twice measured, in the run where it also dropped the star off `Kaffee`, so
    the collapse is done here rather than asked for again."""
    stems = [t.rstrip("*").casefold() for t in terms]
    out = []
    for t, stem in zip(terms, stems):
        family = any(o != stem and o.startswith(stem) for o in stems)
        out.append(t if t.endswith("*") or not family or len(stem) < _MIN_STEM
                   else t + "*")
    return out


def dedupe_terms(terms: list[str]) -> list[str]:
    """Drop terms FTS would run as the same query.

    Matching is case-insensitive and `X*` already matches everything `X` does,
    so `Stelle`/`stelle` and `hiring`/`hiring*` are one query each, not four.
    The model spends a third of its budget on these, and every slot wasted here
    is a sharper term it didn't get to give."""
    terms = [t for t in (_one_trailing_star(t) for t in terms) if t]
    terms = _collapse_families(terms)
    prefixed = {t.rstrip("*").casefold() for t in terms if t.endswith("*")}
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        stem = t.rstrip("*").casefold()
        # A shorter prefix already matches everything this term does, whether it
        # is the same word (`hiring` under `hiring*`) or a longer one built on
        # it (`Kaffeebohnen`, `Rösterei*` under `Röst*`).
        if any(p != stem and stem.startswith(p) for p in prefixed):
            continue
        if not t.endswith("*") and stem in prefixed:
            continue
        key = stem + ("*" if t.endswith("*") else "")
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def trim_broad_terms(conn: sqlite3.Connection, terms: list[str],
                     ceiling: int) -> tuple[list[str], list[tuple[str, int]]]:
    """Drop the widest-matching terms until the candidate set fits `ceiling`.

    One or two terms cause every overflow we've seen: `job` alone matched 1410
    messages, `pay*` 1396. Prose can't prevent it: The prompt already names
    'pay' as a term to avoid and the model emitted `pay*` anyway. Counting what
    each term actually matches in THIS corpus is the check that holds.

    Only ever called when the interest is already over the ceiling, so an
    interest that fits keeps every term it was given."""
    counts = []
    for t in terms:
        q = fts_query([t])
        n = conn.execute(
            "SELECT COUNT(*) FROM messages_fts f JOIN messages m ON m.msg_id=f.rowid "
            "WHERE messages_fts MATCH ? AND m.is_meta = 0", (q,)).fetchone()[0]
        counts.append((t, n))
    counts.sort(key=lambda c: c[1], reverse=True)

    kept, dropped = list(terms), []
    for term, n in counts:
        if len(candidates(conn, kept)) <= ceiling:
            break
        if len(kept) <= 1:
            break
        kept.remove(term)
        dropped.append((term, n))
    return kept, dropped


def expand_terms(conn: sqlite3.Connection, client, interest: sqlite3.Row,
                 force: bool = False) -> list[str]:
    """The interest's search terms, from cache or one LLM call.

    Cached per (interest, version), so editing the prose re-expands rather than
    inheriting stale terms."""
    iid, ver = interest["interest_id"], interest["version"]
    if not force:
        rows = conn.execute(
            "SELECT term FROM interest_terms WHERE interest_id=? AND version=?",
            (iid, ver)).fetchall()
        if rows:
            return [r[0] for r in rows]

    prompt = _EXPAND_PROMPT.format(
        label=_title(interest), description=interest["description"] or _title(interest),
        languages=corpus_languages(conn), n_messages=_corpus_size(conn),
        max_terms=INTEREST_MAX_TERMS)
    # 4000, not the 2000 this ran at until an expansion actually died on it: The
    # terms themselves are ~150 tokens, but flash-lite spends the same budget on
    # thinking, and the stop rule the prompt now asks for invites more of it.
    terms = _call_json(client, prompt, "terms", _TERMS_SCHEMA, 4000) or []
    terms = dedupe_terms([str(t).strip() for t in terms if str(t).strip()])
    terms = terms[:INTEREST_MAX_TERMS]
    if not terms:
        # An interest with no terms retrieves nothing and shows the reader an
        # empty feed forever. Record it so the app can say which of the two
        # empties this is, and so a re-open doesn't pay for the same failure.
        logger.error("expansion returned nothing for interest %d: It has no "
                     "terms and will match nothing", iid)
        conn.execute("UPDATE interests SET expand_failed_version = ? "
                     "WHERE interest_id = ?", (ver, iid))
        conn.commit()
        return []
    conn.executemany(
        "INSERT OR IGNORE INTO interest_terms (interest_id, version, term) VALUES (?,?,?)",
        [(iid, ver, t) for t in terms])
    conn.execute("UPDATE interests SET expand_failed_version = NULL "
                 "WHERE interest_id = ?", (iid,))
    conn.commit()
    return terms


def fts_query(terms: list[str]) -> str:
    """OR the terms into one FTS5 MATCH expression.

    Each term is quoted so punctuation cannot be read as FTS syntax. A trailing
    `*` stays OUTSIDE the quotes, which is FTS5's prefix form ("Kaffee"*)."""
    parts = []
    for t in terms:
        prefix = t.endswith("*")
        bare = t[:-1] if prefix else t
        bare = bare.replace('"', "")
        if not bare:
            continue
        parts.append(f'"{bare}"*' if prefix else f'"{bare}"')
    return " OR ".join(parts)


# ------------------------------------------------------------------- retrieval --

def candidates(conn: sqlite3.Connection, terms: list[str],
               limit: int | None = None) -> list[sqlite3.Row]:
    """Messages matching any expanded term.

    `is_meta` rows (system notices: Joins, subject changes) are excluded, they
    are not conversation and can never satisfy an interest. Own messages ARE
    included: "anyone got a contact into Northwind?" is often the most relevant
    message in the chat."""
    q = fts_query(terms)
    if not q:
        return []
    sql = f"""
        SELECT m.msg_id, m.chat_id, m.ts, m.from_me,
               {_BODY} AS body,
               COALESCE(ct.name, m.sender) AS sender_name,
               COALESCE(c.name, m.chat_id) AS chat_name
        FROM messages_fts f
        JOIN messages m ON m.msg_id = f.rowid
        JOIN chats c ON c.chat_id = m.chat_id
        LEFT JOIN contacts ct ON ct.jid_key = m.sender
        WHERE messages_fts MATCH ?
          AND m.is_meta = 0
          AND {_BODY} IS NOT NULL
        ORDER BY m.ts DESC
    """
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, (q,)).fetchall()


def unjudged(conn: sqlite3.Connection, interest: sqlite3.Row,
             rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Drop candidates already judged at this interest version, unless the
    message body changed since (an edit invalidates its verdict)."""
    iid, ver = interest["interest_id"], interest["version"]
    cached = {
        r[0]: r[1] for r in conn.execute(
            "SELECT msg_id, body_hash FROM interest_hits "
            "WHERE interest_id=? AND version=?", (iid, ver))
    }
    return [r for r in rows
            if r["msg_id"] not in cached
            or cached[r["msg_id"]] != body_hash(r["body"])]


# --------------------------------------------------------------------- context --

# Messages either side of a candidate, sent to the judge along with it. A
# reply-shaped message carries no subject of its own: "is it still available?"
# judged alone can only be rejected, however well it matches, and that shape is
# most of what a broad interest retrieves. Two neighbours is enough to carry the
# antecedent. It roughly triples judge tokens, and more buys little for the
# extra bill. Decision 14.
_CONTEXT = 2

# How far a neighbour may sit from the message it is there to explain. "The two
# rows either side" is not a conversation: Chats go quiet for days and the row
# order spans that silence without noticing. The failure that surfaced it was a
# flat listing judged "General chat about football": Accurately, because its
# window reached 31 hours back into a football chat and 3 hours forward into the
# World Cup. The cut is on the gap between CONSECUTIVE messages as the walk moves
# outward, not on the distance from the candidate: A continuous exchange stays
# whole however long it runs, and a silence ends the window at once. Same shape
# thread.py uses when it cuts on a day boundary.
#
# 30 min, from the corpus: It drops ~36% of neighbour rows, leaves 85% of
# accepted hits with some context and 40% with the full four. A hit left with
# none is judged bare, exactly as it was before decision 14.
_CTX_GAP = 30 * 60


def _ctx_sql(op: str, order: str) -> str:
    return f"""
        SELECT m.msg_id, m.ts, m.from_me, {_BODY} AS body,
               COALESCE(ct.name, m.sender) AS sender_name
        FROM messages m
        LEFT JOIN contacts ct ON ct.jid_key = m.sender
        WHERE m.chat_id = ? AND m.is_meta = 0 AND {_BODY} IS NOT NULL
          AND (m.ts, m.msg_id) {op} (?, ?)
        ORDER BY m.ts {order}, m.msg_id {order}
        LIMIT ?"""


def _walk(from_ts: int, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Neighbours up to the first silence, nearest first (`rows` in that order)."""
    out, prev = [], from_ts
    for r in rows:
        if abs(r["ts"] - prev) > _CTX_GAP:
            break
        out.append(r)
        prev = r["ts"]
    return out


def context_windows(conn: sqlite3.Connection,
                    rows: list[sqlite3.Row]) -> dict[int, list[sqlite3.Row]]:
    """{msg_id: The candidate with its neighbours, chronological}.

    Ordered on (ts, msg_id), not ts alone: Same-second messages are common in
    this corpus, and on ts alone a tied neighbour lands on BOTH sides of the
    candidate: The one message that must not be duplicated is the one nearest
    the match. Bodyless and `is_meta` rows are skipped, the same rows the reader
    never sees, so the window is two neighbours of conversation rather than two
    "Alex joined this group" notices. Each side then walks out only as far as
    `_CTX_GAP` allows."""
    out: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        key = (r["chat_id"], r["ts"], r["msg_id"], _CONTEXT)
        before = _walk(r["ts"], conn.execute(_ctx_sql("<", "DESC"), key).fetchall())
        after = _walk(r["ts"], conn.execute(_ctx_sql(">", "ASC"), key).fetchall())
        out[r["msg_id"]] = [*reversed(before), r, *after]
    return out


# ---------------------------------------------------------------------- judge --

_JUDGE_PROMPT = (
    "Decide which WhatsApp messages match the reader's interest.\n\n"
    "Interest: {label}\n"
    "The reader wants: {description}\n\n"
    "Match the interest AS WRITTEN, including any intent it states: if it asks "
    "for offers, a mention is not enough; if it names a company, a person with "
    "the same name does not count. {languages}\n\n"
    "Each block below is ONE message to judge, marked >, shown with the "
    "messages around it. The context is there to resolve what the marked "
    'message refers to: a reply like "is it still available?" states no subject '
    "of its own, and the messages before it are the only place that subject "
    "exists. Judge the marked message ALONE: A match that appears only in its "
    "context is not a match, or every message near a hit would be one.\n\n"
    "For each message, FIRST name its subject: what it is mainly about, in at "
    "most 8 words, said without reference to the interest. THEN decide whether "
    "that subject is the interest. The message has to BE about the interest, "
    "not touch on it: naming it as one option in a list, as an example, as an "
    "aside, or in passing while the message is really about something else is "
    "NOT a match.\n\n"
    "Messages:\n{messages}\n\n"
    'Respond as JSON: {{"results": [{{"id": <id>, "subject": "<at most 8 '
    'words>", "match": true|false}}]}} with one entry per marked message.'
)

# NO few-shot block here, on purpose. The reader's own labels were briefly fed
# in as examples, and it made accuracy a function of how much the reader had
# rated lately: An interest they never touched judged worse than one they did,
# and the quality would decay the moment they stopped. Everything the judge acts
# on has to come from the interest's own prose (decision 25). Labels stay what
# they were: The measurement (`ut interests-score`), never an input to the thing
# being measured.

# The candidate is what is being judged, so it gets the room. A neighbour only
# has to supply the subject, and 20 of them ride along in every batch.
_BODY_CHARS = 400
_CTX_CHARS = 200


def _who(r: sqlite3.Row) -> str:
    return "Me" if r["from_me"] else (r["sender_name"] or "Unknown")


def judge(client, interest: sqlite3.Row, rows: list[sqlite3.Row],
          languages: str,
          context: dict[int, list[sqlite3.Row]]) -> dict[int, tuple[bool, str]]:
    """One call for a batch of messages -> {msg_id: (verdict, subject)}.

    `languages` and `context` are passed in rather than read here: This runs once
    per batch of 20 and the caller already holds the connection. `context` is
    required, not defaulted: A silent fallback to bare lines would be the old
    blind judge wearing the new prompt, and nothing would report it.

    A message missing from the response is simply not returned, so the caller
    leaves it unjudged and a later run retries it."""
    blocks = []
    for r in rows:
        lines = []
        for n in context.get(r["msg_id"]) or [r]:
            match = n["msg_id"] == r["msg_id"]
            body = (n["body"] or "").replace("\n", " ")[
                :_BODY_CHARS if match else _CTX_CHARS]
            lines.append(f'{">" if match else " "} {_who(n)}: {body}')
        blocks.append(f'[{r["msg_id"]}] in {r["chat_name"]}\n' + "\n".join(lines))
    prompt = _JUDGE_PROMPT.format(
        label=_title(interest),
        description=interest["description"] or _title(interest),
        languages=languages, messages="\n\n".join(blocks))
    results = _call_json(client, prompt, "results", _JUDGE_SCHEMA, 4000) or []
    out: dict[int, tuple[bool, str]] = {}
    valid = {r["msg_id"] for r in rows}
    for item in results:
        if not isinstance(item, dict):
            continue
        try:
            mid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if mid in valid:
            out[mid] = (bool(item.get("match")),
                        str(item.get("subject", ""))[:120])
    return out


# Constrained decoding, not just a JSON mime type. Asking flash-lite for JSON
# and hoping leaves it free to ramble: The first prod run had it emit a 269 KB
# unterminated string and time out twice at 504. A response_schema makes the
# shape unreachable to violate, and max_output_tokens bounds the damage of a
# model that loops anyway.
#
# maxItems has to be in the schema, not just a slice of the parsed list: Without
# it the model runs past max_output_tokens, the JSON comes back cut mid-string,
# and the whole expansion parses to nothing. That cost two interests all their
# terms on the first prod run.
_TERMS_SCHEMA = {
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {"type": "string"},
                             "maxItems": INTEREST_MAX_TERMS}},
    "required": ["terms"],
}
# `subject` comes BEFORE `match` on purpose, and that ordering is the whole
# point of the field. The model emits the keys in schema order, so a field after
# the boolean can only rationalize a verdict already committed to, which is
# what the old `reason` was, and it showed: 8 of the reader's 14 rejections had
# been accepted with a reason that began "Mentions…" or "Discusses…", the judge
# stating the failure and scoring it as a pass anyway. Naming the subject first
# forces the one question the mistakes all turn on (what is this message ABOUT,
# not what does it touch on) to be answered before the verdict exists. The
# subject is what lands in interest_hits.reason: A better diagnostic than the
# rationalization it replaces, and it needs no new column.
_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"},
                       "subject": {"type": "string"},
                       "match": {"type": "boolean"}},
        "required": ["id", "subject", "match"],
    }}},
    "required": ["results"],
}


def _truncated(resp) -> bool:
    """Did the model run out of output budget mid-answer?

    flash-lite counts its own thinking against max_output_tokens, so a prompt
    that invites deliberation can spend the whole budget before it emits any
    JSON. What comes back is then cut mid-string and parses to NOTHING, not a
    short list, an empty one. Measured live at 1988 output tokens against a cap
    of 2000: "Unterminated string starting at: line 1 column 153"."""
    from google.genai import types
    return any(getattr(c, "finish_reason", None) == types.FinishReason.MAX_TOKENS
               for c in (getattr(resp, "candidates", None) or []))


def _call_json(client, prompt: str, key: str, schema: dict, max_tokens: int):
    """One JSON call, returning `key` from the response, or None on failure.

    Retried ONCE at double the cap, and only when the model was cut off rather
    than wrong: That is the one failure a retry can fix, and the salvage the
    truncated text invites (parsing the terms that arrived before the cut) is
    worse than failing, because half a term list looks exactly like a whole
    one."""
    from google.genai import types
    for attempt in range(2):
        try:
            with llm_provider.credit_watch(INTEREST_MODEL):
                resp = client.models.generate_content(
                    model=INTEREST_MODEL, contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json", response_schema=schema,
                        max_output_tokens=max_tokens, temperature=0.1),
                )
            try:
                genai_usage.record(INTEREST_MODEL, getattr(resp, "usage_metadata", None))
            except Exception:
                pass
            if _truncated(resp) and not attempt:
                logger.warning("%s call hit the %d-token cap: Retrying at %d",
                               key, max_tokens, max_tokens * 2)
                max_tokens *= 2
                continue
            data = loads_lenient(resp.text)
            return data.get(key) if isinstance(data, dict) else None
        except Exception as e:
            logger.warning("%s call failed (%s)", key, str(e)[:100])
            return None
    return None


_TITLE_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
}
_TITLE_MAX_WORDS = 3


def title_for(client, description: str) -> str | None:
    """Name an interest in a few words, from the prose the reader wrote.

    The reader fills in one box and never types a name (decision 28), so this is
    the only thing standing between the prose and the list. It has to produce a
    LABEL (the noun you would file this under) not a compressed summary. Two
    ways it drifts off that, both seen on prod:

      - **Scope leaks into the name.** Every description now ends in a "Not:"
        clause (decision 26), and a namer given no word limit folds it in:
        "Salaries" came back as "Salary and Bonus Information". Hence the
        three-word ceiling.
      - **It writes a headline.** Given a list of things a subject does, it
        reaches for a verb and a sentence: "SpaceX launches Starship Starlink".
        An interest is a topic, so its name is a noun phrase.

    The description's PREDOMINANT language, not one it merely quotes: This corpus
    is mostly German, so a German interest with an English title reads as someone
    else's, but descriptions also quote the phrasing to search for ("was
    verdienst du", "brutto"), and an English one that did named itself
    "Gehaltsinformationen".

    None on any failure, and the caller stores no name at all. An absent title
    is a card that shows its prose. A bad one is a card that shows nothing
    else."""
    prompt = (
        "Name this saved search so it reads as a label in a list.\n\n"
        f"Rules: at most {_TITLE_MAX_WORDS} words. No trailing punctuation, no "
        "quotes, no leading article.\n"
        "A NOUN PHRASE, the way a folder or a tag is named. Never a sentence "
        "or a headline, so no verb saying what the subject does: 'SpaceX', not "
        "'SpaceX launches Starship Starlink'.\n"
        "Name the SUBJECT, not the act of searching: 'Apartment offers', not "
        "'Messages about apartments'.\n"
        "Name only what it collects, never its exclusions or its extent: "
        "'Salaries', not 'Salary and Bonus Information'.\n"
        "Write it in the language the text below is WRITTEN IN, judged over the "
        "whole of it. A description may quote example words to search for in "
        "another language; those are the search's subject matter, not its "
        "language, and never decide this.\n\n"
        f"Text:\n{description}")
    title = _call_json(client, prompt, "title", _TITLE_SCHEMA, 128)
    if not isinstance(title, str):
        return None
    return " ".join(title.split()).strip(" .,:;\"'") or None


def cmd_rename(conn: sqlite3.Connection, only: int | None,
               dry_run: bool = False) -> None:
    """Forget a stored title so a fresh one gets derived.

    A name is derived and never typed (decision 28), which leaves one thing
    nothing else covers: When the naming PROMPT improves, the names already on
    disk do not. `_name_unnamed` only fires on a name that is MISSING, and a bad
    name is present. Editing the prose would re-derive it, but that bumps
    `version` and throws away every cached verdict: Far too expensive a way to
    fix a title.

    So this only NULLs. It spends nothing and calls nothing. The server derives
    the replacement on the next read of the list, under whatever the prompt says
    today. `version` is untouched, so no verdict is invalidated.

    Skips DISMISSED interests. Their label is a tombstone that suggest_interests
    matches candidates against by name, and nothing would ever re-derive it,
    `_name_unnamed` deliberately leaves dismissed rows alone, so clearing one
    here would let tonight's clustering offer that subject straight back."""
    where = "WHERE dismissed_at IS NULL" + (" AND interest_id = ?" if only else "")
    params = (only,) if only else ()
    rows = conn.execute(
        f"SELECT interest_id, label FROM interests {where}", params).fetchall()
    todo = [r for r in rows if r["label"]]
    if not todo:
        logger.info("nothing to rename (%d interest(s), none named)", len(rows))
        return
    for r in todo:
        logger.info("[%d] %r -> (re-derived on next read)",
                    r["interest_id"], r["label"])
    if dry_run:
        return
    conn.execute(f"UPDATE interests SET label = NULL {where}", params)
    conn.commit()


# ------------------------------------------------------------------------ run --

def run_interest(conn: sqlite3.Connection, client, interest: sqlite3.Row,
                 budget: RunBudget, limiter: RateLimiter,
                 dry_run: bool = False, limit: int | None = None) -> tuple[int, int]:
    """Expand, retrieve, judge one interest. Returns (accepted, judged).

    `limit` caps how many candidates get judged THIS call, newest first: The
    capped first pass a new interest runs in the request path (decision 15). The
    rest stay unjudged and the next full run picks them up, because the cap is
    applied after `unjudged`, not to the retrieval."""
    iid = interest["interest_id"]
    terms = expand_terms(conn, client, interest)
    if not terms:
        return 0, 0
    # Only on a full pass: A capped one has judged the newest slice of the
    # archive, which is the wrong sample to condemn a term on for good.
    if limit is None:
        terms, weak = trim_weak_terms(conn, iid, interest["version"], terms)
        if weak:
            conn.executemany(
                "DELETE FROM interest_terms WHERE interest_id=? AND version=? "
                "AND term=?", [(iid, interest["version"], t) for t, _, _ in weak])
            conn.commit()
            logger.warning("[%d] %s: dropped %s", iid, interest["label"],
                           ", ".join(f"{t} ({only} accepts for {cost} judged)"
                                     for t, only, cost in weak))
    logger.info("[%d] %s: %d terms", iid, interest["label"], len(terms))

    rows = candidates(conn, terms)
    # The spend guard. A term like "Lisbon" against a Lisbon corpus matches tens
    # of thousands of messages, which is a real bill rather than a rounding
    # error. Drop the widest terms until the set fits rather than refusing the
    # whole interest: An overflow is a couple of loose terms, not a bad interest.
    if len(rows) > INTEREST_MAX_CANDIDATES:
        terms, dropped = trim_broad_terms(conn, terms, INTEREST_MAX_CANDIDATES)
        rows = candidates(conn, terms)
        logger.warning("[%d] %s: over the %d ceiling, dropped %s",
                       iid, interest["label"], INTEREST_MAX_CANDIDATES,
                       ", ".join(f"{t} ({n})" for t, n in dropped))
    if len(rows) > INTEREST_MAX_CANDIDATES:
        logger.error("[%d] %s: %d candidates still exceeds "
                     "INTEREST_MAX_CANDIDATES=%d: Tighten the interest's prose",
                     iid, interest["label"], len(rows), INTEREST_MAX_CANDIDATES)
        return 0, 0

    todo = unjudged(conn, interest, rows)
    if limit and len(todo) > limit:
        logger.info("[%d] capped at %d of %d unjudged", iid, limit, len(todo))
        todo = todo[:limit]
    logger.info("[%d] %d candidates, %d new to judge", iid, len(rows), len(todo))
    if dry_run or not todo:
        return 0, 0

    langs = corpus_languages(conn)
    accepted = judged = 0
    for i in range(0, len(todo), INTEREST_JUDGE_BATCH):
        stop = budget.should_stop()
        if stop:
            logger.warning("[%d] stopped early (%s), %d left",
                           iid, stop, len(todo) - judged)
            break
        batch = todo[i:i + INTEREST_JUDGE_BATCH]
        limiter.wait()
        verdicts = judge(client, interest, batch, langs,
                         context_windows(conn, batch))
        budget.record(bool(verdicts))
        by_id = {r["msg_id"]: r for r in batch}
        conn.executemany(
            "INSERT OR REPLACE INTO interest_hits "
            "(interest_id, msg_id, version, verdict, reason, body_hash) "
            "VALUES (?,?,?,?,?,?)",
            [(iid, mid, interest["version"], int(v), reason,
              body_hash(by_id[mid]["body"]))
             for mid, (v, reason) in verdicts.items()])
        conn.commit()
        judged += len(verdicts)
        accepted += sum(1 for v, _ in verdicts.values() if v)
    logger.info("[%d] judged %d, accepted %d", iid, judged, accepted)
    return accepted, judged


def _drop_verdicts(conn: sqlite3.Connection, interest: sqlite3.Row,
                   budget: RunBudget) -> bool:
    """Clear one interest's cached verdicts so `--re-judge` re-earns them.
    Returns False when the run should stop instead, leaving them in place.

    Verdicts are cached per (interest, msg, version), so a change to the judge
    itself invalidates nothing on its own (unlike a prose edit, which bumps the
    version). `--re-judge` is the deliberate gesture that applies one, and it
    pays the interest's whole bill again.

    Per interest, and only while the budget can still pay: The budget covers the
    WHOLE run, so dropping every interest's verdicts up front spends nothing and
    destroys everything the run then fails to rebuild. On 2026-08-06 that left 3
    of 12 interests with no verdicts at all: 15 minutes cannot re-judge 11.8k
    messages. Stopping early now costs only the interests already re-judged, and
    the rest keep serving their old verdicts until a later run gets to them."""
    stop = budget.should_stop()
    if stop:
        logger.warning("[%d] %s: stopping before re-judge (%s), verdicts kept, "
                       "re-run to continue", interest["interest_id"],
                       interest["label"], stop)
        return False
    n = conn.execute("DELETE FROM interest_hits WHERE interest_id = ?",
                     (interest["interest_id"],)).rowcount
    conn.commit()
    logger.warning("[%d] %s: dropped %d cached verdicts, re-judging now",
                   interest["interest_id"], interest["label"], n)
    return True


def _client():
    key = api_key()
    if not key:
        logger.error("no API key: Set GEMINI_API_KEY")
        return None
    from google import genai
    from google.genai import types as _types
    return genai.Client(
        api_key=key,
        http_options=_types.HttpOptions(timeout=GENAI_TIMEOUT_SEC * 1000))


# ------------------------------------------------------------------------ CLI --

# How far back `--list` looks for "recent". A week covers the nightly timer
# missing a night or two without turning the column into an all-time total.
_RECENT_DAYS = 7


def cmd_list(conn: sqlite3.Connection, recent_days: int = _RECENT_DAYS) -> None:
    """One line per interest, with what the recent passes actually surfaced.

    `hits` alone cannot answer the operational question: A nightly pass moved
    the total by some amount, but from what to what, and for which interest?
    `interest_hits.judged_at` was written from the first version and read by
    nothing. This reads it.

    Caveat worth knowing: `--re-judge` rewrites every row, so everything reads as
    recent for a week afterwards. That is true rather than misleading (they WERE
    all just judged), but it is not new matches."""
    rows = conn.execute("""
        SELECT i.interest_id, i.label, i.source, i.subscribed,
               (SELECT COUNT(*) FROM interest_hits h
                 WHERE h.interest_id = i.interest_id AND h.version = i.version
                   AND h.verdict = 1) AS hits,
               (SELECT COUNT(*) FROM interest_hits h
                 WHERE h.interest_id = i.interest_id AND h.version = i.version
                   AND h.verdict = 1
                   AND h.judged_at >= datetime('now', ?)) AS recent
        FROM interests i
        WHERE i.dismissed_at IS NULL
        ORDER BY i.subscribed DESC, hits DESC""",
        (f"-{int(recent_days)} days",)).fetchall()
    if not rows:
        print("no interests yet: Add one with --add")
        return
    print(f'  {"id":>3}  {"label":<40} {"src":<5} {"hits":>5} '
          f'{f"+{recent_days}d":>6}')
    for r in rows:
        flag = "*" if r["subscribed"] else " "
        # A zero prints as blank: The column is there to be scanned for the
        # interests that moved, and nine zeroes hide the one that didn't.
        print(f'{flag} {r["interest_id"]:>3}  {_title(r)[:40]:<40} '
              f'{r["source"]:<5} {r["hits"]:>5} '
              f'{r["recent"] or "":>6}')


def cmd_show(conn: sqlite3.Connection, iid: int, limit: int) -> None:
    i = conn.execute("SELECT * FROM interests WHERE interest_id=?", (iid,)).fetchone()
    if not i:
        print(f"no interest {iid}")
        return
    print(f'#{iid} {_title(i)}  (v{i["version"]}, {i["source"]}, '
          f'{"subscribed" if i["subscribed"] else "suggested"})')
    print(f'  {i["description"] or ""}\n')
    terms = [r[0] for r in conn.execute(
        "SELECT term FROM interest_terms WHERE interest_id=? AND version=? ORDER BY term",
        (iid, i["version"]))]
    print(f'  terms ({len(terms)}): {", ".join(terms) or "(not expanded yet)"}\n')
    rows = conn.execute(f"""
        SELECT m.ts, h.reason, {_BODY} AS body,
               COALESCE(c.name, m.chat_id) AS chat_name
        FROM interest_hits h
        JOIN messages m ON m.msg_id = h.msg_id
        JOIN chats c ON c.chat_id = m.chat_id
        WHERE h.interest_id=? AND h.version=? AND h.verdict=1
        ORDER BY m.ts DESC LIMIT ?""", (iid, i["version"], limit)).fetchall()
    for r in rows:
        print(f'  {r["chat_name"][:24]:<24} {(r["body"] or "")[:90]}')
        if r["reason"]:
            print(f'  {"":24} -> {r["reason"]}')


def term_stats(conn: sqlite3.Connection, iid: int, version: int,
               terms: list[str]) -> list[tuple[str, int, int, int, int]]:
    """Per-term (term, judged, accepted, only, cost) from the cached verdicts.

    `interest_hits` records which MESSAGE was judged, not which term retrieved
    it, so each term's query is replayed on its own and intersected with the
    verdicts. Free: FTS and a join, no model call.

    `only` and `cost` are the two sides of the term's marginal value: The accepts
    no other term catches, and the messages no other term put in front of the
    judge. Both have to be marginal, because terms overlap heavily: A passenger
    term that only ever co-occurs with a good one books its accepts and reads as
    respectable by raw rate, while a broad term with a terrible rate can still be
    the only thing catching a whole language. The pair is what says which."""
    judged: dict[str, set[int]] = {}
    accepted: dict[str, set[int]] = {}
    for t in terms:
        q = fts_query([t])
        rows = conn.execute(
            "SELECT h.msg_id, h.verdict FROM messages_fts f "
            "JOIN interest_hits h ON h.msg_id = f.rowid "
            "WHERE messages_fts MATCH ? AND h.interest_id = ? AND h.version = ?",
            (q, iid, version)).fetchall() if q else []
        judged[t] = {r[0] for r in rows}
        accepted[t] = {r[0] for r in rows if r[1]}
    acc_matchers = Counter(m for s in accepted.values() for m in s)
    matchers = Counter(m for s in judged.values() for m in s)
    return [(t, len(judged[t]), len(accepted[t]),
             sum(1 for m in accepted[t] if acc_matchers[m] == 1),
             sum(1 for m in judged[t] if matchers[m] == 1))
            for t in terms]


# A term earns its slot by what it ALONE brings back: One accept per this many
# messages it alone puts in front of the judge. The exact value is not
# load-bearing. Scored over nine real interests, the survivors top out at 36
# messages per accept and the cheapest term it condemns costs 126, so anything
# from 40 to 120 gives the same answer: The two populations barely touch.
_COST_PER_ACCEPT = 50
# ...and it has to have had a fair trial before the ratio means anything.
_MIN_TRIAL = 20


def trim_weak_terms(conn: sqlite3.Connection, iid: int, version: int,
                    terms: list[str]) -> tuple[list[str], list[tuple[str, int, int]]]:
    """Drop terms the corpus has measured and found not worth judging.

    `trim_broad_terms` is the spend GUARD: It fires only on an overflow and
    counts raw FTS matches, because at that point nothing has been judged yet.
    This is the opposite end: After a full pass the verdicts say what each term
    actually returned, so a term like Claude's `AI` (1492 judged, 2 accepts no
    other term caught) can be dropped on evidence rather than on prose. The
    prompt has asked twice for exactly this and produced `AI` both times.

    One term at a time, recomputing in between, because the numbers are relative
    to the set: `AI`, `KI` and `LLM` cover each other, so each looks like a
    passenger until the one carrying them goes.

    Dropping a term never removes anything the reader can see: `interest_hits`
    is cumulative and the feed reads it directly. The cost is future recall, and
    only for messages no surviving term would match."""
    kept, dropped = list(terms), []
    while len(kept) > 1:
        weak = [s for s in term_stats(conn, iid, version, kept)
                if s[4] >= _MIN_TRIAL and s[3] * _COST_PER_ACCEPT < s[4]]
        if not weak:
            break
        term, _n, _acc, only, cost = max(weak, key=lambda s: s[4] / (s[3] + 1))
        kept.remove(term)
        dropped.append((term, only, cost))
    return kept, dropped


def score(conn: sqlite3.Connection, iid: int,
          version: int) -> tuple[int, int, int, int]:
    """Judge vs the reader, over labelled messages only -> (tp, fp, fn, tn).

    Scores the JUDGE, not retrieval. A message FTS never retrieved has no
    verdict and cannot appear here, so `fn` means "the judge threw away
    something you wanted", never "recall missed it". Recall of the corpus is a
    separate question with one lever.

    Labels are unversioned by design, so a label given before a prose edit still
    scores the verdicts produced after it. That is the point: It is what makes a
    change measurable rather than arguable."""
    row = conn.execute("""
        SELECT
          COALESCE(SUM(h.verdict = 1 AND f.label = 1), 0) AS tp,
          COALESCE(SUM(h.verdict = 1 AND f.label = 0), 0) AS fp,
          COALESCE(SUM(h.verdict = 0 AND f.label = 1), 0) AS fn,
          COALESCE(SUM(h.verdict = 0 AND f.label = 0), 0) AS tn
        FROM interest_feedback f
        JOIN interest_hits h
          ON h.interest_id = f.interest_id AND h.msg_id = f.msg_id
        WHERE f.interest_id = ? AND h.version = ?""", (iid, version)).fetchone()
    return row[0], row[1], row[2], row[3]


def _print_reasons(conn: sqlite3.Connection, iid: int) -> None:
    """The reader's own words on the cards they rejected.

    The counts above say a verdict was wrong. Only this says what about it was,
    which term dragged the message in, which sense of the word the judge took.
    That is what a prompt or term change is actually written against, so it does
    not belong behind a separate command."""
    rows = conn.execute(f"""
        SELECT f.reason, {_BODY} AS body
        FROM interest_feedback f
        JOIN messages m ON m.msg_id = f.msg_id
        WHERE f.interest_id = ? AND f.label = 0 AND f.reason IS NOT NULL
        ORDER BY f.created_at DESC LIMIT 10""", (iid,)).fetchall()
    for r in rows:
        print(f'      {r["reason"]}')
        print(f'        on: {(r["body"] or "")[:70]}')


def cmd_score(conn: sqlite3.Connection, iid: int | None) -> None:
    where, params = "WHERE subscribed = 1 AND dismissed_at IS NULL", ()
    if iid:
        where, params = "WHERE interest_id = ?", (iid,)
    rows = conn.execute(f"SELECT * FROM interests {where} ORDER BY interest_id",
                        params).fetchall()
    print(f'  {"interest":<28} {"labelled":>8} {"prec":>6} {"recall":>6} '
          f'{"fp":>4} {"fn":>4}')
    total = 0
    for i in rows:
        tp, fp, fn, tn = score(conn, i["interest_id"], i["version"])
        n = tp + fp + fn + tn
        total += n
        prec = f"{100 * tp // (tp + fp)}%" if tp + fp else "-"
        rec = f"{100 * tp // (tp + fn)}%" if tp + fn else "-"
        print(f'  {i["label"][:28]:<28} {n:>8} {prec:>6} {rec:>6} '
              f'{fp:>4} {fn:>4}')
        _print_reasons(conn, i["interest_id"])
    if not total:
        print("\n  No labels yet: Nothing to score. Labels come from the "
              '"not relevant" control in the UI (decision 13).')


def cmd_terms(conn: sqlite3.Connection, iid: int | None) -> None:
    where, params = "WHERE subscribed = 1 AND dismissed_at IS NULL", ()
    if iid:
        where, params = "WHERE interest_id = ?", (iid,)
    for i in conn.execute(
            f"SELECT * FROM interests {where} ORDER BY interest_id",
            params).fetchall():
        iid, ver = i["interest_id"], i["version"]
        terms = [r[0] for r in conn.execute(
            "SELECT term FROM interest_terms WHERE interest_id=? AND version=?",
            (iid, ver))]
        if not terms:
            print(f'#{iid} {i["label"]}: Not expanded yet\n')
            continue
        # The interest's own totals, not the column sums: Terms overlap, so
        # adding them up counts shared messages once per term that matched.
        n, acc = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(verdict),0) FROM interest_hits "
            "WHERE interest_id=? AND version=?", (iid, ver)).fetchone()
        print(f'#{iid} {i["label"]}  (v{ver}, {n} judged, {acc} accepted)')
        print(f'  {"term":<24} {"judged":>7} {"acc":>5} {"rate":>5} {"only":>5} '
              f'{"cost":>5}')
        stats = term_stats(conn, iid, ver, terms)
        for term, tn, tacc, only, cost in sorted(stats, key=lambda s: (s[3], s[2])):
            rate = f"{100 * tacc // tn}%" if tn else "-"
            print(f"  {term[:24]:<24} {tn:>7} {tacc:>5} {rate:>5} {only:>5} "
                  f"{cost:>5}")
        print()


# The judge sees the candidate plus its neighbours, so a recheck bills roughly
# three times what the original blind pass did. Measured at ~$0.0000194 per blind
# judgment on prod. This is the number the estimate below is built on.
_COST_PER_JUDGMENT = 0.00006

_RECHECK_SQL = f"""
    SELECT m.msg_id, m.chat_id, m.ts, m.from_me,
           {_BODY} AS body,
           COALESCE(ct.name, m.sender) AS sender_name,
           COALESCE(c.name, m.chat_id) AS chat_name,
           h.verdict AS was, h.reason AS was_because
    FROM interest_hits h
    JOIN messages m ON m.msg_id = h.msg_id
    JOIN chats c ON c.chat_id = m.chat_id
    LEFT JOIN contacts ct ON ct.jid_key = m.sender
    WHERE h.interest_id = ? AND h.version = ? AND {_BODY} IS NOT NULL
    ORDER BY RANDOM() LIMIT ?"""


def cmd_recheck(conn: sqlite3.Connection, client, iid: int | None,
                sample: int) -> None:
    """Re-judge a random sample of cached verdicts and report the disagreements.

    The instrument for a judge change while `interest_feedback` is empty.
    `--score` is the real measurement and it needs the reader's labels. With
    none, the only honest number is how often the new judge contradicts the old
    one, and the only real evidence is the flipped messages themselves. Says
    which verdict changed, never which was right.

    Writes NOTHING: The connection is opened read-only. A recheck that saved
    its verdicts would destroy the very thing it is comparing against."""
    where, params = "WHERE subscribed = 1 AND dismissed_at IS NULL", ()
    if iid:
        where, params = "WHERE interest_id = ?", (iid,)
    rows = conn.execute(f"SELECT * FROM interests {where} ORDER BY interest_id",
                        params).fetchall()
    logger.info("rechecking up to %d judgments per interest across %d interest(s)"
                ": About $%.2f", sample, len(rows),
                sample * len(rows) * _COST_PER_JUDGMENT)
    langs = corpus_languages(conn)
    limiter = RateLimiter(rpm=LABEL_RPM)
    for i in rows:
        todo = conn.execute(
            _RECHECK_SQL, (i["interest_id"], i["version"], sample)).fetchall()
        if not todo:
            continue
        was = {r["msg_id"]: (bool(r["was"]), r["was_because"]) for r in todo}
        now: dict[int, tuple[bool, str]] = {}
        for n in range(0, len(todo), INTEREST_JUDGE_BATCH):
            batch = todo[n:n + INTEREST_JUDGE_BATCH]
            limiter.wait()
            now |= judge(client, i, batch, langs, context_windows(conn, batch))
        flips = {m: v for m, v in now.items() if v[0] != was[m][0]}
        tightened = sum(1 for m in flips if was[m][0])
        print(f'\n#{i["interest_id"]} {i["label"]}: {len(now)} re-judged '
              f"with context")
        print(f"  agreed {len(now) - len(flips)}  |  accept -> reject "
              f"{tightened}  |  reject -> accept {len(flips) - tightened}")
        by_id = {r["msg_id"]: r for r in todo}
        for mid, (verdict, reason) in list(flips.items())[:8]:
            arrow = "accept -> REJECT" if was[mid][0] else "reject -> ACCEPT"
            print(f'  {arrow}  {(by_id[mid]["body"] or "")[:80]}')
            print(f'      was: {was[mid][1]}   now: {reason}')
    genai_usage.log_report("interests recheck")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--add", metavar="LABEL")
    ap.add_argument("--describe", metavar="PROSE", default=None)
    ap.add_argument("--show", type=int, metavar="ID")
    ap.add_argument("--terms", type=int, nargs="?", const=0, metavar="ID",
                    help="per-term judged/accepted/only/cost from cached "
                         "verdicts (free); no ID reports every subscribed "
                         "interest")
    ap.add_argument("--score", type=int, nargs="?", const=0, metavar="ID",
                    help="judge vs the reader's labels (free); no ID scores "
                         "every subscribed interest")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--interest", type=int, default=None, help="run just this one")
    ap.add_argument("--re-expand", action="store_true",
                    help="discard cached terms and expand again (after a prompt "
                         "change; prose edits re-expand on their own via version)")
    ap.add_argument("--re-judge", action="store_true",
                    help="discard cached VERDICTS and judge again (after a judge "
                         "change; PAID, ~$0.25 for a full pass). Works one "
                         "interest at a time and stops when the run budget is "
                         "out; interests it did not reach keep their verdicts. "
                         "Keeps the reader's labels, which are unversioned by "
                         "design")
    ap.add_argument("--budget", type=int, default=None, metavar="SEC",
                    help=f"wall-clock ceiling for the whole run (default "
                         f"{INTEREST_BUDGET_SEC}, or "
                         f"{INTEREST_REJUDGE_BUDGET_SEC} with --re-judge)")
    ap.add_argument("--rename", action="store_true",
                    help="forget the stored title(s) so the app derives fresh "
                         "ones on the next read. Free, and no verdict is "
                         "invalidated. For after the naming prompt changes")
    ap.add_argument("--recheck", type=int, nargs="?", const=50, metavar="N",
                    help="re-judge N sampled cached verdicts and report the "
                         "disagreements, writing nothing (paid, ~$0.003/50)")
    ap.add_argument("--dry-run", action="store_true",
                    help="expand and count candidates, judge nothing")
    args = ap.parse_args()

    # The report paths only read, and they are the ones exposed as prod maint
    # verbs, so open read-only there and let SQLite enforce it, not the reader.
    # `--recheck` is one of them despite calling the model: It compares verdicts,
    # it does not produce them.
    ro = (args.list or args.terms is not None or args.score is not None
          or args.recheck is not None)
    conn = sqlite3.connect(f"file:{args.db}?mode=ro" if ro else args.db, uri=ro)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    if args.add:
        cur = conn.execute(
            "INSERT INTO interests (label, description, source, subscribed) "
            "VALUES (?,?,'user',1)", (args.add, args.describe))
        conn.commit()
        print(f"added interest {cur.lastrowid}: {args.add}")
        return 0
    if args.show:
        cmd_show(conn, args.show, args.limit)
        return 0
    if args.terms is not None:
        cmd_terms(conn, args.terms or None)
        return 0
    if args.score is not None:
        cmd_score(conn, args.score or None)
        return 0
    if args.recheck is not None:
        client = _client()
        if client is None:
            return 1
        cmd_recheck(conn, client, args.interest, args.recheck)
        return 0
    if args.rename:
        cmd_rename(conn, args.interest, args.dry_run)
        return 0
    if args.list or not args.run:
        cmd_list(conn)
        return 0

    client = _client()
    if client is None:
        return 1
    where = "WHERE subscribed = 1 AND dismissed_at IS NULL"
    params: tuple = ()
    if args.interest:
        where, params = "WHERE interest_id = ?", (args.interest,)
    rows = conn.execute(f"SELECT * FROM interests {where}", params).fetchall()
    if not rows:
        logger.error("no matching interests")
        return 1

    ids = [r["interest_id"] for r in rows]
    holes = ",".join("?" * len(ids))
    if args.re_expand:
        conn.execute(
            f"DELETE FROM interest_terms WHERE interest_id IN ({holes})", ids)
        conn.commit()
        logger.info("dropped cached terms for %d interest(s)", len(ids))
    # The default budget is the NIGHTLY guardrail: The timer wants the pass back
    # before the next one fires. `--re-judge` is a foreground operator command
    # that has to re-earn every verdict it just dropped, so it gets its own,
    # longer ceiling instead of inheriting a limit meant for a different job.
    budget_sec = args.budget if args.budget is not None else (
        INTEREST_REJUDGE_BUDGET_SEC if args.re_judge else INTEREST_BUDGET_SEC)
    budget = RunBudget(budget_sec, INTEREST_CIRCUIT_TRIP)
    limiter = RateLimiter(rpm=LABEL_RPM)
    total_acc = total_judged = 0
    for interest in rows:
        if args.re_judge and not _drop_verdicts(conn, interest, budget):
            break
        acc, judged = run_interest(
            conn, client, interest, budget, limiter, args.dry_run)
        total_acc += acc
        total_judged += judged
    logger.info("done: Judged %d, accepted %d across %d interest(s)",
                total_judged, total_acc, len(rows))
    # Unconditional: A --dry-run judges nothing but still pays for expansion,
    # and CLAUDE.md wants every run's actual spend reported.
    genai_usage.log_report("interests")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

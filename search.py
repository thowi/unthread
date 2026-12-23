#!/usr/bin/env python3
"""Search over passages: How the archive is cut for it, and how a query is
matched and re-ranked. search_index.py builds the index from this, server.py
answers queries with it.

A passage is a stretch of one chat, cut where the conversation goes quiet. A
query runs two retrievers over the same passages: FTS5 for the words it
contains, a vector for what it means. Their rankings are merged by reciprocal
rank, and a model reads the top of the merge and keeps what actually matches.
Words find names and numbers exactly, the vector finds a description that
shares no word with the chat, and the model tells the two kinds of near miss
apart.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from config import (
    EMBED_DIM, EMBED_MODEL, SEARCH_DOC_TASK, SEARCH_GAP_S, SEARCH_MAX_CHARS,
    SEARCH_MAX_MSGS, THREAD_TZ,
)

TZ = ZoneInfo(THREAD_TZ)

# What search reads of a message `m`: Its text or caption, for an image also what
# it shows, for a voice message the transcript. The summary leads, because the
# prompts and the embedding cut a long message off after its first few hundred
# characters.
_TEXT = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"
_IMAGE = "'Image: ' || im.description || COALESCE(char(10) || im.text, '')"
BODY = (f"COALESCE({_TEXT} || char(10) || {_IMAGE}, {_TEXT}, {_IMAGE}, "
        "COALESCE(vt.summary || char(10), '') || vt.text)")
BODY_JOIN = ("LEFT JOIN voice_transcripts vt ON vt.msg_id = m.msg_id "
             "LEFT JOIN image_descriptions im ON im.msg_id = m.msg_id")

# A row is (msg_id, ts, from_me, sender, body). `body` is None for a message
# with no text (media without a caption, description or transcript). It still
# belongs to its passage. A hit can open on it. It adds nothing to what is
# embedded or read.
Row = tuple[int, int, int, str | None, str | None]


def passages(rows: list[Row]) -> list[list[Row]]:
    """Cut one chat's rows, in time order, into passages.

    Greedy from the chat's first message, so the cut only ever moves at the END
    when messages arrive: Every earlier passage keeps its text and its vector."""
    out: list[list[Row]] = []
    cur: list[Row] = []
    chars = 0
    for r in rows:
        n = len(r[4] or "")
        if cur and (r[1] - cur[-1][1] > SEARCH_GAP_S or len(cur) >= SEARCH_MAX_MSGS
                    or chars + n > SEARCH_MAX_CHARS):
            out.append(cur)
            cur, chars = [], 0
        cur.append(r)
        chars += n
    if cur:
        out.append(cur)
    return out


def _who(r: Row) -> str:
    return "Me" if r[2] else (r[3] or "?")


def render(chat_name: str | None, rows: list[Row]) -> str:
    """The text a passage is embedded as: Chat and date, then who said what.
    The names are in it because people search by them ("what Anna said")."""
    day = datetime.fromtimestamp(rows[0][1], TZ).strftime("%Y-%m-%d")
    lines = [f"{chat_name or '?'} · {day}"]
    lines += [f"{_who(r)}: {r[4][:300]}" for r in rows if r[4]]
    return "\n".join(lines)


def content_hash(text: str) -> str:
    """What a passage's vector was made from. The model and task are in it, so
    changing either re-embeds everything on the next run."""
    key = f"{EMBED_MODEL}|{SEARCH_DOC_TASK}|{EMBED_DIM}|{text}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def fts_any(q: str) -> str:
    """Free text as an FTS5 query matching ANY of its words, longer ones as
    prefixes. A description is not a phrase: "the dentist Anna recommended"
    must still reach a message that only names Anna. BM25 ranks the rare words
    up and "the" down. Each token is quoted, so FTS syntax cannot be injected."""
    toks = re.findall(r"\w+", q)
    return " OR ".join(f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in toks)


def rrf(*rankings: list, k: int = 60) -> list:
    """Reciprocal-rank fusion: Keys ordered by summed 1/(k + rank). Needs no
    score calibration between FTS and cosine, which share no scale."""
    score: dict = {}
    for ranking in rankings:
        for i, key in enumerate(ranking):
            score[key] = score.get(key, 0.0) + 1 / (k + i + 1)
    return sorted(score, key=lambda key: -score[key])


def mark(text: str, q: str) -> str:
    """Wrap the words of `q` found in `text` in `[...]`, the markers the app's
    Snippet highlights. Short words are skipped: Marking every "the" is noise."""
    toks = [t for t in re.findall(r"\w+", q) if len(t) >= 3]
    if not toks:
        return text
    pat = re.compile(r"\b(?:" + "|".join(map(re.escape, toks)) + r")\w*", re.I)
    return pat.sub(lambda m: f"[{m.group(0)}]", text)


# --- re-ranking ----------------------------------------------------------------
# The model sees the query and the merged candidates, each numbered, and returns
# only the ones that match, best first. Dropping is the point: The two
# retrievers always return SOMETHING, and most of it is a near miss.

_RERANK_PROMPT = (
    "Someone is looking for a conversation in their WhatsApp archive. They "
    "describe it from memory, often vaguely, and not always in the language it "
    "was held in. Below are numbered passages from the archive, each a stretch "
    "of one chat with numbered messages.\n\n"
    "Return the passages that are what they are looking for, best match first, "
    "each with the number of the message that matches best. Leave out every "
    "passage that does not match: An empty list is a fine answer. Reply with "
    'JSON: {{"hits": [{{"passage": n, "message": n}}]}}.\n\n'
    "They are looking for: {q}\n\n{passages}"
)
RERANK_SCHEMA = {
    "type": "object",
    "properties": {"hits": {"type": "array", "items": {
        "type": "object",
        "properties": {"passage": {"type": "integer"},
                       "message": {"type": "integer"}},
        "required": ["passage", "message"],
    }}},
    "required": ["hits"],
}
# Per line and per passage, so 30 candidates stay near 10k input tokens.
_RERANK_LINE_CHARS = 200
_RERANK_PASSAGE_CHARS = 1800


def numbered(cands: list[tuple[str | None, list[Row]]],
             line_chars: int = _RERANK_LINE_CHARS,
             passage_chars: int = _RERANK_PASSAGE_CHARS) -> str:
    """Candidates given as (chat name, rows), as numbered passages of numbered
    messages. Messages keep their position in the passage as their number, text
    or not, so the number the model names indexes `rows` directly."""
    blocks = []
    for p, (name, rows) in enumerate(cands, 1):
        day = datetime.fromtimestamp(rows[0][1], TZ).strftime("%Y-%m-%d")
        lines, size = [f"[{p}] {name or '?'} · {day}"], 0
        for m, r in enumerate(rows, 1):
            if not r[4]:
                continue
            line = f"  {m}. {_who(r)}: {r[4][:line_chars]}"
            size += len(line)
            if size > passage_chars:
                break
            lines.append(line)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def rerank_prompt(q: str, cands: list[tuple[str | None, list[Row]]]) -> str:
    return _RERANK_PROMPT.format(q=q, passages=numbered(cands))


def parse_rerank(v, sizes: list[int]) -> list[tuple[int, int]]:
    """The model's answer as (candidate index, row index) pairs, 0-based, in its
    order. Out-of-range numbers and repeats are dropped rather than trusted, and
    a message number that misses its passage falls back to the first row."""
    out, seen = [], set()
    for h in (v or {}).get("hits") or []:
        try:
            p, m = int(h["passage"]) - 1, int(h["message"]) - 1
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= p < len(sizes) or p in seen:
            continue
        seen.add(p)
        out.append((p, m if 0 <= m < sizes[p] else 0))
    return out


def window(rows: list[Row], i: int, before: int = 2, after: int = 2) -> list[Row]:
    """The rows a hit shows: Its best message with a little context, text only."""
    texts = [j for j, r in enumerate(rows) if r[4]]
    if not texts:
        return rows[i:i + 1]
    # The anchor itself may be a photo: Centre on the nearest message with text.
    at = min(range(len(texts)), key=lambda k: abs(texts[k] - i))
    return [rows[j] for j in texts[max(0, at - before):at + after + 1]]

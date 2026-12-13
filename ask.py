"""Questions about the whole archive, answered from the passages a search finds.

Thread Q&A reads one thread whole. Here the archive is too big to read, so the
question is first turned into search queries, one per corpus language, the
passage search (search.py) finds the top passages, and one call answers from
those alone, citing the messages each claim rests on.
"""
from __future__ import annotations

import json
import re

import search

# A follow-up like "and when?" names nothing to search for: The earlier turns
# go into the rewrite too, so the queries carry their subject.
_REWRITE_PROMPT = (
    "Someone asks a question of their WhatsApp archive. {languages}\n\n"
    "Write search queries that find the messages holding the answer: One query "
    "for each language above, made of the words people would actually type in "
    "a chat about it (names, places, things), not the question itself. A query "
    "matches messages that contain ANY of its words, so leave out filler words."
    "\n\n{history}Their question: {question}\n\n"
    'Reply with JSON: {{"queries": ["...", "..."]}}.'
)
REWRITE_SCHEMA = {
    "type": "object",
    "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
    "required": ["queries"],
}
_MAX_QUERIES = 4

# The thread_qa.py layout: The question before and after the passages, and its
# language named first. See the comment on thread_qa._PROMPT.
_ANSWER_PROMPT = (
    "Someone asks a question of their WhatsApp archive. A search found the "
    "numbered passages below, each a stretch of one chat with its date and "
    "numbered messages. \"Me\" is the person asking. Many passages will not be "
    "about the question: Ignore those.\n\n"
    "Answer from the passages only. If they do not say, answer that the "
    "archive does not say: Never guess or fill in from elsewhere. Be brief, a "
    "sentence or a few short points.\n\n"
    "Cite every claim. List the messages it rests on in \"citations\", each as "
    "its passage and message number, and put the citation's place in that list, "
    "counting from 1, in square brackets right after the claim, like [1] or "
    "[1][2]. Keep quoted words in their original language.\n\n"
    "Their question: {question}\n\n"
    "Write the answer in the language of their question, even when the "
    "passages are in another language.\n\n"
    "{history}The passages:\n{passages}\n\n"
    "Their question again: {question}\n\n"
    'Reply with JSON: {{"question_language": "...", "answer": "...", '
    '"citations": [{{"passage": n, "message": n}}]}}.'
)
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "question_language": {"type": "string"},
        "answer": {"type": "string"},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"passage": {"type": "integer"},
                           "message": {"type": "integer"}},
            "required": ["passage", "message"],
        }},
    },
    "required": ["question_language", "answer", "citations"],
}
# 30 passages at this size stay near 20k input tokens.
_LINE_CHARS = 400
_PASSAGE_CHARS = 2500

# A run of markers, "[1]", "[1][2]" or "[1, 2]", with the space before it.
_MARKER = re.compile(r"(\s*)((?:\[\d+(?:\s*,\s*\d+)*\])+)")


def _history(history: list[tuple[str, str]]) -> str:
    # An earlier answer's markers point into ITS passages, not these.
    earlier = "".join(
        f"Question: {q}\nAnswer: {_MARKER.sub('', a).strip()}\n\n"
        for q, a in history)
    return f"What they asked before:\n\n{earlier}" if earlier else ""


def rewrite_prompt(languages: str, history: list[tuple[str, str]],
                   question: str) -> str:
    return _REWRITE_PROMPT.format(languages=languages, history=_history(history),
                                  question=question)


def parse_queries(v, question: str) -> list[str]:
    """The model's queries, trimmed and deduplicated. The question itself when
    it gave none, so a bad rewrite still searches."""
    out, seen = [], set()
    for q in (v or {}).get("queries") or []:
        q = str(q).strip()
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out[:_MAX_QUERIES] or [question]


def answer_prompt(cands: list[tuple[str | None, list[search.Row]]],
                  history: list[tuple[str, str]], question: str) -> str:
    return _ANSWER_PROMPT.format(
        question=question, history=_history(history),
        passages=search.numbered(cands, _LINE_CHARS, _PASSAGE_CHARS))


# The "answer" value's opening quote. The strict schema writes the keys in
# order, so the answer streams before its citations.
_ANSWER_START = re.compile(r'"answer"\s*:\s*"')
# The value's closed escapes and plain characters, up to its end or the cut.
_JSON_CHARS = re.compile(r'(?:[^"\\]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*')


def answer_so_far(raw: str) -> str:
    """The answer text that a partial ANSWER_SCHEMA reply holds so far."""
    start = _ANSWER_START.search(raw)
    if not start:
        return ""
    # A cut inside an escape stops the match before it, so this always parses.
    return json.loads('"' + _JSON_CHARS.match(raw, start.end()).group() + '"')


def parse_answer(v, sizes: list[int]) -> tuple[str, list[tuple[int, int]]]:
    """The answer text and its citations as (candidate index, row index) pairs,
    0-based. Citations the passages cannot hold are dropped, repeats merged,
    and the markers in the text renumbered to match: A marker to a dropped
    citation is removed rather than left pointing at the wrong message."""
    cites: list[tuple[int, int]] = []
    renum: dict[int, int] = {}
    for n, c in enumerate((v or {}).get("citations") or [], 1):
        try:
            p, m = int(c["passage"]) - 1, int(c["message"]) - 1
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= p < len(sizes):
            continue
        pair = (p, m if 0 <= m < sizes[p] else 0)
        if pair not in cites:
            cites.append(pair)
        renum[n] = cites.index(pair) + 1

    def sub(match: re.Match) -> str:
        kept = [renum[int(n)] for n in re.findall(r"\d+", match.group(2))
                if int(n) in renum]
        marks = "".join(f"[{n}]" for n in dict.fromkeys(kept))
        return match.group(1) + marks if marks else ""

    text = _MARKER.sub(sub, str((v or {}).get("answer") or ""))
    return text.strip(), cites

"""Questions about one thread, answered from its messages.

The summary box on a thread answers "what was this about". This answers the
follow-up: The reader asks, the model reads the whole thread (the longest is a
few hundred messages, so nothing is cut) and the earlier questions in the same
box, and answers from that alone.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from config import THREAD_TZ

TZ = ZoneInfo(THREAD_TZ)

# A row is (ts, from_me, sender, body).
Row = tuple[int, int, str | None, str | None]

# The question comes twice, before and after the thread, and the model names
# its language before it answers. With the question only at the end, an English
# question about a German thread came back in German about half the time, also
# when told to answer in the question's language. This layout: 12 of 12.
_PROMPT = (
    "Someone asks about one conversation from their WhatsApp archive, each "
    "message with its time and sender. \"Me\" is the person asking.\n\n"
    "Answer from the conversation only. If it does not say, answer that it "
    "does not say: Never guess or fill in from elsewhere. Be brief, a sentence "
    "or a few short points.\n\n"
    "Their question: {question}\n\n"
    "Write the answer in the language of their question, even when the "
    "conversation is in another language.\n\n"
    "{history}The conversation ({chat}):\n{messages}\n\n"
    "Their question again: {question}\n\n"
    'Reply with JSON: {{"question_language": "...", "answer": "..."}}.'
)
SCHEMA = {
    "type": "object",
    "properties": {"question_language": {"type": "string"},
                   "answer": {"type": "string"}},
    "required": ["question_language", "answer"],
}


def _line(r: Row) -> str:
    ts, from_me, sender, body = r
    when = datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")
    return f"[{when}] {'Me' if from_me else sender or '?'}: {body or '[media]'}"


def prompt(chat: str | None, rows: list[Row], history: list[tuple[str, str]],
           question: str) -> str:
    earlier = "".join(f"Question: {q}\nAnswer: {a}\n\n" for q, a in history)
    return _PROMPT.format(
        chat=chat or "?", messages="\n".join(map(_line, rows)),
        history=f"What they asked before:\n\n{earlier}" if earlier else "",
        question=question)

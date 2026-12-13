#!/usr/bin/env python3
"""What languages this archive is actually written in, as a line for a prompt.

Both Interests prompts used to state "a mix of German (including Swiss German)
and English": One user's archive written into the code, wrong for the next user
and for a third language. Count it instead: Py3langid over a sample of the
corpus, aggregated into shares.

Shares, not a list: Told "75% German and 20% English", the model allocates its
term budget proportionally instead of splitting it evenly.

Aggregation is why py3langid is enough. Per message it is beaten by lingua
("danke dir vielmals" -> Turkish), but on 4,000 real messages the two land within
1.1 points on the only number consumed here, and lingua is a 164.5 MB wheel
against ~1 MB of pure Python on numpy we already depend on. Revisit only if we
ever need the language of one SPECIFIC message.

The candidate set is deliberately unrestricted. Narrowing it to the seven
languages a European archive might plausibly contain would move the parochialism
rather than remove it. The tail never exceeds 0.3% against a real second language
at 21.9%, so the gates below already kill it, and a Polish user gets Polish with
no config change.


"""
from __future__ import annotations

import logging
import re
import sqlite3
from collections import Counter

logger = logging.getLogger("languages")

_TTL_SEC = 3600
# Sample rather than census. 4,000 messages already gave shares stable to ~1
# point across three independent detectors, so this is comfortable headroom at
# ~1.4s of classification.
_SAMPLE = 20_000
# Below ~25 characters every detector is guessing. It also makes the denominator
# "substantial messages", the right one for a prompt about vocabulary.
_MIN_CHARS = 25
# Set from the 22%-vs-0.3% gap between a real second language and the noise tail.
_MIN_SHARE = 0.02
# Not a significance floor, only a floor on "more than a fluke": A bare
# percentage degenerates at small n, where 2% of a fresh user's 40 messages is a
# single forwarded line.
_MIN_MESSAGES = 5
# The term budget is 30. Splitting it six ways helps nobody.
TOP_N = 3

# Swiss German is the one thing that stays hand-rolled: No detector has a `gsw`
# class (py3langid guesses Luxembourgish), and both it and lingua fold it into
# German, which is what we want for the SHARE. But "Swiss spellings occur" is a
# real instruction to the expander that no detector can provide, so detect it
# separately as a flag. Stored as a `gsw` row, which py3langid can never emit.
_SWISS = re.compile(r"\b(nöd|isch|gseh|öppis|hoi|gaht|hoi zäme|merci vilmal)\b",
                    re.IGNORECASE)

_BODY = "COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''))"

# py3langid's 97 classes. The model is told "German", not "de": A name is what it
# reasons about.
_NAMES = {
    "af": "Afrikaans", "am": "Amharic", "an": "Aragonese", "ar": "Arabic",
    "as": "Assamese", "az": "Azerbaijani", "be": "Belarusian", "bg": "Bulgarian",
    "bn": "Bengali", "br": "Breton", "bs": "Bosnian", "ca": "Catalan",
    "cs": "Czech", "cy": "Welsh", "da": "Danish", "de": "German",
    "dz": "Dzongkha", "el": "Greek", "en": "English", "eo": "Esperanto",
    "es": "Spanish", "et": "Estonian", "eu": "Basque", "fa": "Persian",
    "fi": "Finnish", "fo": "Faroese", "fr": "French", "ga": "Irish",
    "gl": "Galician", "gu": "Gujarati", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "ht": "Haitian Creole", "hu": "Hungarian",
    "hy": "Armenian", "id": "Indonesian", "is": "Icelandic", "it": "Italian",
    "ja": "Japanese", "jv": "Javanese", "ka": "Georgian", "kk": "Kazakh",
    "km": "Khmer", "kn": "Kannada", "ko": "Korean", "ku": "Kurdish",
    "ky": "Kyrgyz", "la": "Latin", "lb": "Luxembourgish", "lo": "Lao",
    "lt": "Lithuanian", "lv": "Latvian", "mg": "Malagasy", "mk": "Macedonian",
    "ml": "Malayalam", "mn": "Mongolian", "mr": "Marathi", "ms": "Malay",
    "mt": "Maltese", "nb": "Norwegian", "ne": "Nepali", "nl": "Dutch",
    "nn": "Norwegian", "no": "Norwegian", "oc": "Occitan", "or": "Odia",
    "pa": "Punjabi", "pl": "Polish", "ps": "Pashto", "pt": "Portuguese",
    "qu": "Quechua", "ro": "Romanian", "ru": "Russian", "rw": "Kinyarwanda",
    "se": "Northern Sami", "si": "Sinhala", "sk": "Slovak", "sl": "Slovenian",
    "sq": "Albanian", "sr": "Serbian", "sv": "Swedish", "sw": "Swahili",
    "ta": "Tamil", "te": "Telugu", "th": "Thai", "tl": "Tagalog",
    "tr": "Turkish", "ug": "Uyghur", "uk": "Ukrainian", "ur": "Urdu",
    "vi": "Vietnamese", "vo": "Volapük", "wa": "Walloon", "xh": "Xhosa",
    "zh": "Chinese", "zu": "Zulu",
}

# What the model already assumes absent a hint, so the fallback costs nothing.
# Never fall back to this archive's own German-and-English: That is the worst
# possible hint for the fresh Spanish-speaking user the fallback exists to serve.
_FALLBACK = "The chats are in English."


def corpus_languages(conn: sqlite3.Connection) -> str:
    """One sentence naming the archive's languages and their shares.

    Self-refreshing: Recomputes first if the stored counts are missing or older
    than an hour. The refresh policy belongs here, with the data, not in each
    caller: Otherwise every consumer has to remember to trigger it, and the
    second one to forget ships a stale prompt. Call sites are a plain read.

    An hour is for the case that actually wants freshness, the initial-ingest
    ramp. An established archive's language mix is its slowest-moving property.
    """
    rows = _stored(conn)
    if rows is None:
        rows = _refresh(conn)
    return _sentence(rows)


def _stored(conn: sqlite3.Connection) -> list[tuple[str, int, float]] | None:
    """The cached counts, or None when they are missing or stale."""
    try:
        rows = conn.execute(
            "SELECT lang, msgs, share FROM corpus_languages "
            "WHERE computed_at > datetime('now', ?) ORDER BY share DESC",
            (f"-{_TTL_SEC} seconds",)).fetchall()
    except sqlite3.Error:
        return None                     # unmigrated DB: Recompute, never raise
    return [tuple(r) for r in rows] or None


def _refresh(conn: sqlite3.Connection) -> list[tuple[str, int, float]]:
    """Reclassify a sample and store the result. Returns the new counts.

    Two callers can decide the row is stale at the same moment: The server
    expanding an interest and the pipeline judging one. Harmless: The upsert is
    idempotent and both compute the same answer, so a race wastes a few seconds.
    Do not add locking.
    """
    # RANDOM(), not the newest N. This archive is 96% German before 2020 and 89%
    # English after 2023, so a recency-weighted sample would describe the last
    # few months while the FTS query it informs runs over all of it. 0.7s against
    # 0.05s for the cheap ordering, once an hour.
    bodies = [r[0] for r in conn.execute(
        f"SELECT {_BODY} AS body FROM messages m "
        f"WHERE m.is_meta = 0 AND LENGTH({_BODY}) >= ? "
        "ORDER BY RANDOM() LIMIT ?", (_MIN_CHARS, _SAMPLE))]
    counts = _classify(bodies)
    _store(conn, counts)
    return counts


def _classify(bodies: list[str]) -> list[tuple[str, int, float]]:
    """(lang, msgs, share) for every language passing the gates, biggest first."""
    if not bodies:
        return []
    import py3langid

    tally = Counter(py3langid.classify(b)[0] for b in bodies)
    total = sum(tally.values())
    out = [(lang, n, n / total) for lang, n in tally.most_common(TOP_N)
           if n >= _MIN_MESSAGES and n / total >= _MIN_SHARE]
    swiss = sum(1 for b in bodies if _SWISS.search(b))
    if swiss >= _MIN_MESSAGES:
        out.append(("gsw", swiss, swiss / total))
    return out


def _store(conn: sqlite3.Connection, counts: list[tuple[str, int, float]]) -> None:
    """Replace the stored counts. A read-only caller keeps its result anyway.

    Classification happens before this, so the write is one short transaction:
    the server and the pipeline share this DB, and a write held open across a
    couple of seconds of work is the contention already seen elsewhere.
    """
    try:
        with conn:
            conn.execute("DELETE FROM corpus_languages")
            conn.executemany(
                "INSERT INTO corpus_languages (lang, msgs, share) VALUES (?,?,?)",
                counts)
    except sqlite3.Error as e:
        logger.debug("not caching corpus languages: %s", e)


def _sentence(counts: list[tuple[str, int, float]]) -> str:
    """Render the counts as the line the prompts interpolate."""
    swiss = any(lang == "gsw" for lang, _, _ in counts)
    parts = []
    for lang, _, share in counts:
        if lang == "gsw":
            continue
        name = _NAMES.get(lang, lang)
        if lang == "de" and swiss:
            name += " (Swiss German spellings occur)"
        parts.append(f"{round(share * 100)}% {name}")
    if not parts:
        return _FALLBACK
    listed = " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1
                          else parts)
    return f"The chats are roughly {listed}."

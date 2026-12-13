#!/usr/bin/env python3
"""Which emoji I actually react with, so the reaction picker offers mine first.

The picker used to offer WhatsApp's six defaults, which are WhatsApp's guess at
what everyone uses, not what this archive says I reach for. Count instead, and
count REACTIONS ONLY: The picker sends a reaction, so a reaction is the only
event that records the choice it is trying to predict. Emoji typed into message
text are a different habit and are deliberately left out.

Only the last year counts, and inside it a reaction fades: Half weight at
three months, a quarter at six. What I reached for last week says more about
what I will reach for next than what I reached for in 2019, and the picker is
useless if its front row is a habit I have dropped.

Ranked in two tiers:

  1. MINE, by decayed weight. Reactions the bridge attributed to me,
     plus the ones I sent from the app. Reactions I made on my phone before the
     bridge existed are unattributable, because the backup names no reactor, so
     they simply don't count.
  2. EVERYONE'S, by the same measure over every reaction in the archive. Only
     ever the filler under tier 1, and a better one than a list shipped in the
     code: It is what my own chats actually get reacted to with. Note `n_all`
     counts mine too, so it is the archive, not "the others".

The picker wants a fixed number of buttons, and I may only ever have reacted
with seven emoji. Tier 2 is what fills the rest, so the shape stays the same
whatever the history behind it. The six WhatsApp defaults survive only as the
client's last resort, for an archive with no reactions in it at all.

Stored in `emoji_usage` rather than counted per request, and kept current from
both ends: `refresh` recounts from scratch (migrate.py, so every deploy and
every analyze run), and the send path bumps a single row (BUMP_SQL), so an emoji
I just picked is ranked before the next recount. A refresh REPLACES the table,
so the two can't drift apart.

Usage:
    uv run emoji_stats.py [--db ...] [--top N]
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import time
from collections import Counter, defaultdict

# What the picker shows before it falls back to the defaults.
TOP_N = 17

# How far back a reaction counts at all, and how fast it fades inside that. An
# emoji I have not reached for in a year is not a habit any more, whatever it
# once was, so the window is a hard cut rather than a very small weight. Set
# together: At a 90-day half-life the year boundary is already down to 6%, so the
# window costs the ranking almost nothing and just keeps the table from carrying
# a decade of dead rows.
WINDOW_DAYS = 365
HALF_LIFE_DAYS = 90

# One emoji as a person sees it: A pictographic base plus whatever renders into
# the same glyph: A skin tone, the emoji-presentation selector, ZWJ-joined parts
# (👍🏽, 👩‍👧‍👦), a regional-indicator pair (🇨🇭), a keycap (1️⃣).
#
# Two classes of base, because presentation differs: A codepoint that is emoji by
# default counts on its own, while one that is TEXT by default (→ ™ ⌘) counts
# only when it carries U+FE0F. Without that split every arrow in every message
# would rank as an emoji.
_EMOJI_DEFAULT = "\U0001F000-\U0001FAFF☀-➿⬀-⯿"
_TEXT_DEFAULT = ("©®™←-⇿⌀-⏿■-◿"
                 "⤀-⫿〰〽㊗㊙")
_TONE = "\U0001F3FB-\U0001F3FF"
_VS16 = "️"
_ATOM = f"(?:[{_EMOJI_DEFAULT}][{_TONE}]?{_VS16}?|[{_TEXT_DEFAULT}]{_VS16})"
_EMOJI_RE = re.compile(
    f"(?:[\U0001F1E6-\U0001F1FF]{{2}}"      # flag
    f"|[0-9#*]{_VS16}?⃣"               # keycap
    f"|{_ATOM}(?:‍{_ATOM})*)")         # base, or a ZWJ sequence of them

# One send, ranked immediately. Its weight is 1.0 rather than a decay against
# the last refresh's clock: Refresh runs nightly, so the reaction being ranked is
# at most a day younger than the weights it joins, worth 0.8%.
BUMP_SQL = ("INSERT INTO emoji_usage (emoji, n, n_all, w, w_all) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(emoji) DO UPDATE SET n = n + excluded.n, "
            "n_all = n_all + excluded.n_all, w = w + excluded.w, "
            "w_all = w_all + excluded.w_all")

# The two tiers, as one ordering: Everything I have reacted with inside the
# window, by my own decayed weight, then the rest of the archive's by its.
# Shared with server.py so the endpoint and the CLI can't rank differently.
TOP_SQL = ("SELECT emoji FROM emoji_usage "
           "ORDER BY (w > 0) DESC, w DESC, w_all DESC, emoji LIMIT ?")


# The codepoints below U+1F000 that ALREADY draw as emoji (Unicode's
# Emoji_Presentation=Yes). Everything else down there is a text glyph by default
# and needs U+FE0F to become one, which is the split `normalize` turns on.
#
# The distinction is not cosmetic: A variation sequence exists only for the TEXT
# ones, so `✅ + U+FE0F` is a sequence no emoji table matches, and a receiver
# draws a missing-glyph box for it. That is how a green tick reached its
# recipient as an empty square (feedback #2, 2026-08-24).
#
# Ranges, from emoji-data.txt. Stable: No codepoint here has changed class since
# these blocks were encoded, and anything new is allocated above U+1F000.
_EMOJI_PRESENTATION = frozenset(cp for lo, hi in (
    (0x231A, 0x231B), (0x23E9, 0x23EC), (0x23F0, 0x23F0), (0x23F3, 0x23F3),
    (0x25FD, 0x25FE), (0x2614, 0x2615), (0x2648, 0x2653), (0x267F, 0x267F),
    (0x2693, 0x2693), (0x26A1, 0x26A1), (0x26AA, 0x26AB), (0x26BD, 0x26BE),
    (0x26C4, 0x26C5), (0x26CE, 0x26CE), (0x26D4, 0x26D4), (0x26EA, 0x26EA),
    (0x26F2, 0x26F3), (0x26F5, 0x26F5), (0x26FA, 0x26FA), (0x26FD, 0x26FD),
    (0x2705, 0x2705), (0x270A, 0x270B), (0x2728, 0x2728), (0x274C, 0x274C),
    (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757), (0x2795, 0x2797),
    (0x27B0, 0x27B0), (0x27BF, 0x27BF), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
) for cp in range(lo, hi + 1))


def normalize(e: str) -> str:
    """One spelling per emoji, and the spelling that is safe to SEND.

    A text-default codepoint (❤ ☀ ✌) is the same emoji as its U+FE0F form, and
    WhatsApp sends both. Left alone they rank as two, and the bare one draws as a
    black text glyph on the picker button.

    An emoji-default one (✅ ⭐ ❌) is the mirror image: The selector is not part
    of it, no variation sequence is defined for it, and adding one produces
    something the receiving client cannot match. Both directions are corrected
    here rather than only at the send path, because what the picker offers IS a
    row of this table and goes out on the wire exactly as stored."""
    if len(e) == 2 and e[1] == _VS16 and ord(e[0]) in _EMOJI_PRESENTATION:
        return e[0]
    if len(e) == 1 and ord(e) < 0x1F000 and ord(e) not in _EMOJI_PRESENTATION:
        return e + _VS16
    return e


def counts(text: str | None) -> Counter[str]:
    """Every emoji in `text`, with how often it occurs. Applied to the one emoji
    a reaction carries: It normalizes the spelling and drops anything that isn't
    an emoji, so a stray body can't enter the ranking."""
    return Counter(normalize(e) for e in _EMOJI_RE.findall(text)) if text else Counter()


def _weight(age_s: float) -> float:
    """How much a reaction that old still counts. 1.0 today, 0.5 at the
    half-life, and never negative age: A clock skew must not inflate a row."""
    return 0.5 ** (max(age_s, 0.0) / 86400 / HALF_LIFE_DAYS)


def refresh(conn: sqlite3.Connection, now: int | None = None) -> int:
    """Recount both tiers from the last year of reactions and REPLACE the stored
    ranking. Returns the number of distinct emoji stored.

    `now` is the clock the decay is measured against. Tests pin it.
    """
    now = int(time.time()) if now is None else now
    cutoff = now - WINDOW_DAYS * 86400
    n_mine: Counter[str] = Counter()
    n_all: Counter[str] = Counter()
    w_mine: defaultdict[str, float] = defaultdict(float)
    w_all: defaultdict[str, float] = defaultdict(float)

    def add(emoji: str | None, ts: int, is_mine: bool) -> None:
        # counts() normalizes the spelling and drops a body that isn't an emoji.
        for e, k in counts(emoji).items():
            w = k * _weight(now - ts)
            n_all[e] += k
            w_all[e] += w
            if is_mine:
                n_mine[e] += k
                w_mine[e] += w

    # A NULL ts fails `>= cutoff` and drops out, which is what we want: A
    # reaction we can't date can't be placed in the window.
    for emoji, from_me, ts in conn.execute(
            "SELECT emoji, from_me, ts FROM reactions WHERE ts >= ?", (cutoff,)):
        add(emoji, ts, bool(from_me))
    # Reactions I sent from the app are in the queue whether or not the bridge
    # managed to attribute the re-ingested copy back to me, so both are read. The
    # small overlap costs one double count on a handful of rows and no ordering.
    for emoji, ts in conn.execute(
            "SELECT body, created_at FROM wa_send_queue WHERE kind = 'react' "
            "AND status = 'sent' AND created_at >= ?", (cutoff,)):
        add(emoji, ts, True)

    with conn:
        conn.execute("DELETE FROM emoji_usage")
        conn.executemany(
            "INSERT INTO emoji_usage (emoji, n, n_all, w, w_all) VALUES (?,?,?,?,?)",
            [(e, n_mine[e], n, w_mine[e], w_all[e]) for e, n in n_all.most_common()])
    return len(n_all)


def top(conn: sqlite3.Connection, limit: int = TOP_N) -> list[str]:
    """The emoji to offer, best first: Mine by my own decayed weight, then the
    archive's by its. Empty only on an archive with no reactions in the last
    year at all."""
    return [r[0] for r in conn.execute(TOP_SQL, (limit,))]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="unthread.db")
    ap.add_argument("--top", type=int, default=TOP_N)
    args = ap.parse_args()
    conn = sqlite3.connect(args.db)
    n = refresh(conn)
    print(f"emoji_usage: {n} distinct emoji")
    print("  " + " ".join(top(conn, args.top)))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

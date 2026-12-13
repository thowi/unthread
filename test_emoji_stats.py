#!/usr/bin/env python3
"""emoji_stats: What I actually react with, counted from the last year's reactions.

    uv run --with pytest python -m pytest -q test_emoji_stats.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

import emoji_stats

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

CHAT = "a@g.us"
NOW = 1_770_000_000      # the clock every test's decay is measured against
DAY = 86400


class CountsTest(unittest.TestCase):
    def test_plain_text_has_none(self):
        self.assertEqual(emoji_stats.counts("no emoji here (2026-08-20)"), {})
        self.assertEqual(emoji_stats.counts(None), {})

    def test_repeats_are_counted(self):
        self.assertEqual(emoji_stats.counts("😂😂 ok 😂"), {"😂": 3})

    def test_one_glyph_is_one_emoji(self):
        """Skin tone, ZWJ sequence, flag and keycap each count once, not once
        per codepoint: The picker renders the whole grapheme on one button."""
        for text, want in [("👍🏽", "👍🏽"), ("👩‍👧", "👩‍👧"), ("🇨🇭", "🇨🇭"), ("1️⃣", "1️⃣")]:
            self.assertEqual(emoji_stats.counts(text), {want: 1}, text)

    def test_text_arrow_is_not_an_emoji(self):
        """A codepoint that is text by default counts only with U+FE0F, or every
        arrow in every message would rank."""
        self.assertEqual(emoji_stats.counts("a → b"), {})
        self.assertEqual(emoji_stats.counts("a ➡️ b"), {"➡️": 1})

    def test_both_spellings_of_a_heart_are_one_emoji(self):
        self.assertEqual(emoji_stats.counts("❤️ ❤"), {"❤️": 2})

    def test_both_spellings_of_a_tick_are_one_emoji_too(self):
        """And the canonical one is the BARE tick, the mirror of the heart."""
        self.assertEqual(emoji_stats.counts("✅️ ✅"), {"✅": 2})


class NormalizeTest(unittest.TestCase):
    """What the picker stores is what goes out on the wire, so `normalize` is
    picking the spelling the recipient's client has to be able to match."""

    def test_a_text_default_emoji_gains_the_selector(self):
        for bare, want in [("❤", "❤️"), ("✌", "✌️"), ("☑", "☑️"), ("☀", "☀️")]:
            self.assertEqual(emoji_stats.normalize(bare), want, bare)

    def test_an_emoji_default_one_loses_it(self):
        """U+FE0F on ✅ is not a defined variation sequence, so no emoji table
        matches it and the receiver draws a missing-glyph box. That is how a
        green tick arrived as an empty square (feedback #2, 2026-08-24)."""
        for cp in ("\u2705", "\u2b50", "\u274c", "\u26a1", "\u2b1c"):
            self.assertEqual(emoji_stats.normalize(cp + "\ufe0f"), cp, cp)

    def test_it_leaves_everything_else_alone(self):
        for e in ["👍", "👍🏽", "🇨🇭", "👩\u200d👧", "😂", "❤️", "✅"]:
            self.assertEqual(emoji_stats.normalize(e), e, e)


class WeightTest(unittest.TestCase):
    def test_today_counts_fully(self):
        self.assertEqual(emoji_stats._weight(0), 1.0)

    def test_the_half_life_halves_it(self):
        self.assertAlmostEqual(
            emoji_stats._weight(emoji_stats.HALF_LIFE_DAYS * DAY), 0.5)

    def test_a_reaction_from_the_future_is_not_worth_more(self):
        """Clock skew between the phone and the box must not inflate a row."""
        self.assertEqual(emoji_stats._weight(-30 * DAY), 1.0)


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(SCHEMA) as f:
            self.db.executescript(f.read())
        self.db.execute("INSERT INTO chats (chat_id, in_scope) VALUES (?, 1)", (CHAT,))
        self.msg(1, "hi")
        self.actor = 0

    def tearDown(self):
        self.db.close()

    def msg(self, msg_id: int, text: str):
        self.db.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_meta,"
            " is_media, text, source, ingested_at) "
            "VALUES (?,?,?,0,?,0,0,?,'ios','2026-08-20 12:00:00')",
            (msg_id, CHAT, f"m{msg_id}", NOW, text))

    def react(self, emoji: str, from_me: int = 0, days: int = 0, n: int = 1):
        """`n` reactions with `emoji`, `days` old. Distinct actors, since the
        reactions PK is (msg_id, actor)."""
        for _ in range(n):
            self.actor += 1
            self.db.execute(
                "INSERT INTO reactions (msg_id, actor, emoji, ts, from_me) "
                "VALUES (1, ?, ?, ?, ?)",
                (f"p{self.actor}", emoji, NOW - days * DAY, from_me))

    def sent(self, emoji: str, days: int = 0):
        """A reaction sent from the app, sitting in the send queue."""
        self.actor += 1
        self.db.execute(
            "INSERT INTO wa_send_queue (action_id, chat_id, kind, body, status,"
            " created_at) VALUES (?, ?, 'react', ?, 'sent', ?)",
            (f"a{self.actor}", CHAT, emoji, NOW - days * DAY))

    def refresh(self) -> int:
        return emoji_stats.refresh(self.db, now=NOW)

    def top(self, limit: int = emoji_stats.TOP_N) -> list[str]:
        return emoji_stats.top(self.db, limit)

    def row(self, emoji: str):
        return self.db.execute(
            "SELECT n, n_all, w, w_all FROM emoji_usage WHERE emoji = ?",
            (emoji,)).fetchone()

    # -- what counts ----------------------------------------------------------
    def test_message_text_is_not_counted(self):
        """The picker predicts a reaction, so only reactions are evidence for
        it. Emoji I type into messages are a different habit."""
        self.msg(2, "😀 😀 😀 😀 😀")
        self.react("🎉", from_me=1)
        self.refresh()
        self.assertEqual(self.top(), ["🎉"])

    def test_reactions_sent_from_the_app_count(self):
        self.sent("🎉")
        self.refresh()
        self.assertEqual(self.top(), ["🎉"])

    def test_ranked_by_frequency(self):
        self.react("😂", from_me=1, n=3)
        self.react("🎉", from_me=1, n=2)
        self.react("🙏", from_me=1)
        self.refresh()
        self.assertEqual(self.top(), ["😂", "🎉", "🙏"])

    # -- the two tiers --------------------------------------------------------
    def test_mine_outrank_everyone_elses(self):
        """Tier 1 is what I react with, however rare: An emoji three other
        people are fond of must not push mine out of the front of the picker."""
        self.react("🎉", n=3)
        self.react("😂", from_me=1)
        self.refresh()
        self.assertEqual(self.top(), ["😂", "🎉"])

    def test_the_archive_fills_the_picker(self):
        """The point of tier 2: One emoji of my own still gets a full picker."""
        self.react("😂", from_me=1)
        for e in ["🎉", "🙏", "❤️", "🔥", "👏"]:
            self.react(e)
        self.assertEqual(self.refresh(), 6)
        self.assertEqual(self.top()[0], "😂")
        self.assertEqual(len(self.top()), 6)

    def test_others_rank_among_themselves_by_frequency(self):
        self.react("🎉")
        self.react("🙏", n=3)
        self.refresh()
        self.assertEqual(self.top(), ["🙏", "🎉"])

    def test_one_persons_reaction_is_not_everyones(self):
        """from_me is read per row: My 🙏 must not make three other people's
        🙏 mine."""
        self.react("🙏", from_me=1)
        self.react("🙏", n=3)
        self.refresh()
        n, n_all, _, _ = self.row("🙏")
        self.assertEqual((n, n_all), (1, 4))

    # -- the window and the decay ---------------------------------------------
    def test_a_reaction_older_than_the_window_is_dropped(self):
        self.react("😴", from_me=1, days=emoji_stats.WINDOW_DAYS + 1, n=50)
        self.react("🎉", from_me=1)
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.top(), ["🎉"])

    def test_an_undatable_reaction_is_dropped(self):
        """The backup gives some reactions no timestamp, and a reaction we
        can't date can't be placed in the window."""
        self.db.execute("INSERT INTO reactions (msg_id, actor, emoji, ts, from_me) "
                        "VALUES (1, 'x', '😴', NULL, 1)")
        self.assertEqual(self.refresh(), 0)

    def test_recent_outranks_frequent(self):
        """Three reactions from nine months ago are worth 3 × 0.125, so one from
        today beats them. This is the whole point of the decay."""
        self.react("😴", from_me=1, days=270, n=3)
        self.react("🎉", from_me=1)
        self.refresh()
        self.assertEqual(self.top(), ["🎉", "😴"])

    def test_the_half_life_is_applied_to_the_stored_weight(self):
        self.react("🎉", from_me=1, days=emoji_stats.HALF_LIFE_DAYS, n=2)
        self.refresh()
        n, _, w, _ = self.row("🎉")
        self.assertEqual(n, 2)
        self.assertAlmostEqual(w, 1.0)

    def test_decay_applies_to_the_filler_tier_too(self):
        self.react("😴", days=270, n=3)
        self.react("🎉")
        self.refresh()
        self.assertEqual(self.top(), ["🎉", "😴"])

    # -- refresh vs. the send-path bump ---------------------------------------
    def test_refresh_replaces_rather_than_adds(self):
        """A send bumps a row between refreshes. The recount must not stack on
        top of those bumps, or every emoji drifts up by its own send count."""
        self.react("😂", from_me=1)
        self.refresh()
        self.db.execute(emoji_stats.BUMP_SQL, ("😂", 1, 1, 1.0, 1.0))
        self.refresh()
        n, _, w, _ = self.row("😂")
        self.assertEqual((n, w), (1, 1.0))

    def test_a_bump_ranks_before_the_next_refresh(self):
        self.react("😂", from_me=1, n=2)
        self.refresh()
        for _ in range(3):
            self.db.execute(emoji_stats.BUMP_SQL, ("🎉", 1, 1, 1.0, 1.0))
        self.assertEqual(self.top(), ["🎉", "😂"])

    def test_top_is_limited(self):
        for e in "😂🎉🙏":
            self.react(e, from_me=1)
        self.refresh()
        self.assertEqual(len(self.top(2)), 2)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Seed a few sample Interests, so a first run has something to judge.

They take NO caller arguments: deploy/maint.sh's allowlist gives mutating verbs
no arguments on purpose, and user-authored interests belong behind the API (PR2),
not behind sudo.

Idempotent: An interest whose label already exists is left alone, prose and all,
so re-running never clobbers an edit. It does NOT know about deletion, though,
an interest the reader removed in the app comes back here, so this runs only on
an explicit `ut interests-seed`, never from the hourly pass. See interests.sh.

Usage:
    uv run seed_interests.py [--db unthread.db]
"""
from __future__ import annotations

import argparse
import sqlite3

from config import DEFAULT_DB

# (label, description). The description IS the spec: The judge reads it verbatim,
# so it states the intent ("inquiries", "offers", "tips") rather than the subject
# alone.
_SEEDS: list[tuple[str, str]] = [
    ("Cycling routes",
     "Recommended bike routes and tours: Distances, elevation, surface, where to "
     "stop on the way. Not: Bike repairs, commuting logistics, or cycling races "
     "on TV."),
    ("Board games",
     "Board and card game recommendations, game nights, rules questions, new "
     "releases worth buying. Not video games, and not a 'game' as in a football "
     "match."),
    ("Flea markets",
     "Flea markets, swap meets and yard sales in the neighborhood: Dates, places, "
     "what is on offer ('Flohmarkt'). Not single items listed on an online "
     "marketplace."),
    ("Hiking",
     "Hikes and day trips on foot: Trail tips, huts, conditions, how to get to the "
     "start. Not mere invitations to go for a walk."),
    ("Recipes",
     "Recipes and cooking tips someone shares or asks for: Dishes, ingredients, "
     "techniques. Not restaurant plans or who brings what to a party."),
    ("Concerts",
     "Concerts and live music: Upcoming gigs, tickets on offer, festival lineups. "
     "Not: Streaming links or playlists on their own."),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    added = 0
    for label, description in _SEEDS:
        exists = conn.execute(
            "SELECT 1 FROM interests WHERE label = ?", (label,)).fetchone()
        if exists:
            continue
        conn.execute(
            "INSERT INTO interests (label, description, source, subscribed) "
            "VALUES (?, ?, 'user', 1)", (label, description))
        added += 1
    conn.commit()
    total = conn.execute(
        "SELECT COUNT(*) FROM interests WHERE subscribed = 1").fetchone()[0]
    conn.close()
    print(f"seeded {added} new interest(s), {total} subscribed in total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

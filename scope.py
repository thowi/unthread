#!/usr/bin/env python3
"""Compute chat scope: Which chats are large enough for expensive processing.

Only large group chats get disentanglement / thread embeddings / topic
clustering / labels: 1:1s and small groups have no interleaved threads to
untangle and don't repay the API spend. Size is proxied by how many distinct
people have actually SPOKEN, plus me, not by the group roster. `chats.n_members`
is the true current roster, but it's the wrong question here: A long-dead
16-person event group down to 3 members still has 16 people's interleaved
history to untangle.

  n_participants = COUNT(DISTINCT speaker for non-meta incoming msgs) + (1 if I
                   ever spoke in the chat), where a speaker is a contact, not a
                   raw `sender` string (see _RECOMPUTE_SQL)
  in_scope       = n_participants >= SCOPE_MIN_PARTICIPANTS AND NOT is_announce

Size is a proxy for "are there parallel conversations to untangle", and it is
wrong in one direction that size alone can never catch: An ANNOUNCE group (only
admins can send) is a newsletter. It can have a thousand members and still hold
no discussion at all, so threading it produces day-buckets of unrelated
broadcasts and spends embedding/label budget on them. `chats.is_announce` comes
from the protocol via the bridge (see bridge/group.go), so this is WhatsApp's own
answer, not a heuristic, and it costs nothing to honor.

Flipping a chat OUT of scope is deliberately non-destructive: Existing threads
are left in place (nothing deletes them), they just stop being listed
(server.py's `_listed_sql`) and stop being fed to any later pass. If the group
ever stops being announce-only, the next run puts it back in scope and the
pipeline picks up where it left off.

Deterministic, no API. Idempotent: Just recomputes both columns. Nothing is
deleted. Out-of-scope chats stay fully ingested and full-text searchable, they
just get no threads/topics/embeddings.

Usage:
    uv run scope.py [--db unthread.db] [--min N]
"""
from __future__ import annotations

import argparse
import sqlite3

from config import DEFAULT_DB, SCOPE_MIN_PARTICIPANTS

# Distinct non-meta incoming speakers, + 1 if I ever sent in the chat. A speaker
# is counted per CONTACT, not per raw `sender` string: One human reaches us under
# up to three sender values: The phone backup writes the export's display name
# ("Lena Fakename"), the bridge writes the bare LID ("66900000002994"), and a live
# bridge message writes the WhatsApp push name ("Laura"). Counting raw senders
# therefore triples a small group. contacts maps both the LID and the phone id to
# the same name, and the backup's display name IS that name, so
# COALESCE(contact name, sender) collapses all three onto one identity.
_RECOMPUTE_SQL = """
UPDATE chats SET n_participants = (
    SELECT COUNT(DISTINCT COALESCE(ct.name, m.sender))
    FROM messages m
    LEFT JOIN contacts ct
      ON ct.jid_key = COALESCE(
             NULLIF(substr(m.sender_jid, 1, instr(m.sender_jid, '@') - 1), ''),
             m.sender)
     AND ct.name IS NOT NULL AND ct.name <> ''
    WHERE m.chat_id = chats.chat_id
      AND m.is_meta = 0 AND m.from_me = 0 AND m.sender IS NOT NULL
) + (
    SELECT EXISTS(
        SELECT 1 FROM messages m
        WHERE m.chat_id = chats.chat_id AND m.from_me = 1
    )
)
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--min", type=int, default=SCOPE_MIN_PARTICIPANTS,
                    help="min distinct speakers to be in-scope (default %(default)s)")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute(_RECOMPUTE_SQL)
    conn.execute(
        "UPDATE chats SET in_scope = "
        "(n_participants >= ? AND COALESCE(is_announce, 0) = 0)", (args.min,))
    conn.commit()

    n_chats, n_in = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(in_scope), 0) FROM chats"
    ).fetchone()
    n_announce = conn.execute(
        "SELECT COUNT(*) FROM chats WHERE COALESCE(is_announce, 0) = 1 "
        "AND n_participants >= ?", (args.min,)).fetchone()[0]
    msgs_in, msgs_all = conn.execute("""
        SELECT
          COALESCE(SUM(CASE WHEN c.in_scope = 1 AND m.is_meta = 0 THEN 1 ELSE 0 END), 0),
          COALESCE(SUM(CASE WHEN m.is_meta = 0 THEN 1 ELSE 0 END), 0)
        FROM messages m JOIN chats c ON c.chat_id = m.chat_id
    """).fetchone()
    conn.close()

    pct_chats = 100 * n_in / n_chats if n_chats else 0
    pct_msgs = 100 * msgs_in / msgs_all if msgs_all else 0
    print(f"scope: min_participants={args.min}")
    print(f"  in-scope chats:   {n_in}/{n_chats} ({pct_chats:.0f}%)")
    if n_announce:
        print(f"  held out as announce-only (big enough, but broadcast): {n_announce}")
    print(f"  in-scope non-meta msgs: {msgs_in}/{msgs_all} ({pct_msgs:.0f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

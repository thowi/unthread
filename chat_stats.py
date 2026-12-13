"""The derived per-chat facts behind the chat list, and how to read them.

Answering "is this chat archived / when did it last move / how many are open"
live means scanning every message in the chat, and the biggest chat here holds
138k of them: 4913ms for one chat-list page load. `chat_stats` (db/schema.sql)
precomputes the clock-independent half of those answers, refreshed only for the
chats the triggers flagged. 161ms.

The split is the point. Archive state is time-independent, so it can be cached.
Snooze state is `snoozed_until > now()`, which changes with no write at all, so
it can NOT: It stays live here in `SNOOZE_CTE`, driven off ix_triage_snoozed,
which covers ~10 rows in the whole corpus.

Nothing here restates what "visible" or "archived" mean: The recompute uses
triage_sql's own fragments, so the cached numbers cannot drift from the
definitions the write-back and the thread-scoped queries still evaluate live.

See docs/query-performance.md.
"""
from __future__ import annotations

import sqlite3

import triage_sql

_V = triage_sql.VISIBLE_MSG
# A muted thread is gone from the app, messages included and under every lens, so
# the two timestamps a chat row can name must not see one. Left out of the counts
# on purpose: Those decide which chats are LISTED, and that is a separate
# question from which message the row names.
_UNMUTED = f"NOT {triage_sql.msg_thread_muted()}"
_TS = "CAST(m.ts AS INTEGER)"

# The seven facts, recomputed from scratch for a set of chats. Deliberately not
# incremental: An incremental counter can be wrong in ways nothing notices, while
# a full recompute of one chat is ~1.7ms and cannot be.
_SELECT = f"""
    SELECT m.chat_id, COUNT(*), SUM(m.from_me = 0),
           MAX({_TS}),
           MAX(CASE WHEN {_UNMUTED} THEN {_TS} END),
           MAX(CASE WHEN {_UNMUTED} AND tr.archived_at IS NULL THEN {_TS} END),
           SUM(tr.archived_at IS NULL),
           SUM(m.from_me = 0 AND tr.archived_at IS NULL)
      FROM messages m
      LEFT JOIN message_triage tr ON tr.msg_id = m.msg_id
     WHERE {_V} AND m.chat_id IN ({{scope}})
     GROUP BY m.chat_id
"""

_UPSERT = """
INSERT INTO chat_stats(chat_id, n_vis, n_in, last_ts, feed_ts, open_ts,
                       unarch_all, unarch_in)
{select}
ON CONFLICT(chat_id) DO UPDATE SET
  n_vis = excluded.n_vis, n_in = excluded.n_in, last_ts = excluded.last_ts,
  feed_ts = excluded.feed_ts, open_ts = excluded.open_ts,
  unarch_all = excluded.unarch_all, unarch_in = excluded.unarch_in
"""

_DIRTY = "SELECT chat_id FROM chat_stats_dirty"

REFRESH = _UPSERT.format(select=_SELECT.format(scope=_DIRTY))
REBUILD = _UPSERT.format(select=_SELECT.format(scope="SELECT chat_id FROM chats"))

# A chat whose last visible message just went away would otherwise keep a stale
# row, and the chat list treats "has a row" as "has something to render".
_NOTHING_TO_RENDER = (f"NOT EXISTS (SELECT 1 FROM messages m "
                      f"WHERE m.chat_id = chat_stats.chat_id AND {_V})")
PRUNE = (f"DELETE FROM chat_stats WHERE chat_id IN ({_DIRTY}) "
         f"AND {_NOTHING_TO_RENDER}")
PRUNE_ALL = f"DELETE FROM chat_stats WHERE {_NOTHING_TO_RENDER}"

# Clearing a flag is a CLAIM THAT THE CHAT IS NOW SETTLED, so it is checked
# rather than assumed: A flag survives unless that chat's cached row already
# equals a fresh recompute, in either direction (stale row, missing row, row that
# should be gone). A write that lands mid-refresh therefore keeps its flag and
# the next settle picks it up.
#
# `DELETE FROM chat_stats_dirty` was the bug behind the 2026-08-06 wedge. The
# safety argument was that SQLite serialises writers, so nothing can add a mark
# between the recompute and the clear: True across CONNECTIONS, and this app has
# exactly one, shared by every request (see server.lifespan). Two overlapping
# coroutines interleave their statements INSIDE one transaction, so an archive
# landed between REFRESH and CLEAR, was committed by the refresh's own commit,
# and had its flag deleted un-acted-on. The chat then stayed listed forever,
# because re-archiving it updates no row (the upsert only stamps messages with no
# mark yet), fires no trigger, and so never flags it again.
#
# One extra recompute of the dirty chats, on the path that was already the rare
# one. MATERIALIZED so it is evaluated once, not once per EXCEPT arm.
CLEAR = f"""
WITH fresh AS MATERIALIZED ({_SELECT.format(scope=_DIRTY)}),
     cached AS (SELECT chat_id, n_vis, n_in, last_ts, feed_ts, open_ts,
                       unarch_all, unarch_in
                  FROM chat_stats WHERE chat_id IN ({_DIRTY}))
DELETE FROM chat_stats_dirty WHERE chat_id NOT IN (
    SELECT chat_id FROM (SELECT * FROM cached EXCEPT SELECT * FROM fresh)
    UNION
    SELECT chat_id FROM (SELECT * FROM fresh EXCEPT SELECT * FROM cached))
"""

# 2us, so the common (clean) read never takes the write lock. That matters: The
# pipeline writes out of process, and a GET that blocks on the write lock is the
# failure mode behind the 30s busy_timeout.
#
# But a reader asking this is NOT a substitute for a writer settling itself: The
# guard and the reader's own query are separate awaits on a shared connection, so
# a write committing between them is answered with stats that predate it. Writes
# made by this process publish their recompute in their own commit. This guard
# only covers the ones that didn't (the pipeline). See server._archive_msgs.
DIRTY_GUARD = "SELECT EXISTS(SELECT 1 FROM chat_stats_dirty)"

# What doctor.py and the tests compare against: chat_stats as a from-scratch
# recompute would produce it. Rows here = drift.
DRIFT = f"""
SELECT chat_id, n_vis, n_in, last_ts, feed_ts, open_ts, unarch_all, unarch_in
  FROM chat_stats
EXCEPT
SELECT m.chat_id, COUNT(*), SUM(m.from_me = 0), MAX({_TS}),
       MAX(CASE WHEN {_UNMUTED} THEN {_TS} END),
       MAX(CASE WHEN {_UNMUTED} AND tr.archived_at IS NULL THEN {_TS} END),
       SUM(tr.archived_at IS NULL),
       SUM(m.from_me = 0 AND tr.archived_at IS NULL)
  FROM messages m LEFT JOIN message_triage tr ON tr.msg_id = m.msg_id
 WHERE {_V} GROUP BY m.chat_id
"""


def rebuild(conn: sqlite3.Connection) -> int:
    """Recompute every chat from scratch and clear the dirty set. 218ms on a
    310k-message corpus: Cheap enough that correctness never has to depend on
    the triggers being exhaustive, which is what closes the one hole they have
    (a migration that rebuilds a table drops its triggers silently).

    Sync, for migrate.py and the tests. The server has its own async copy."""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(REBUILD)
    conn.execute(PRUNE_ALL)
    conn.execute(CLEAR)
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM chat_stats").fetchone()[0]


def refresh(conn: sqlite3.Connection) -> None:
    """Settle just the flagged chats. ONE transaction, always, and CLEAR checks
    its own claim rather than trusting the transaction to have kept writes out,
    which is what a shared connection does not do. See CLEAR."""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(REFRESH)
    conn.execute(PRUNE)
    conn.execute(CLEAR)
    conn.commit()


# ------------------------------------------------------------- the read path --
# Snooze facts, live. ~10 rows via ix_triage_snoozed, and they depend on now(),
# so they can never be cached. MATERIALIZED because the outer query joins it once
# per chat and SQLite would otherwise re-evaluate it per row.
_NOW = "strftime('%s','now')"
_SNZ = f"tr.snoozed_until > {_NOW}"
_LAPSED = f"(tr.archived_at IS NULL AND tr.snoozed_until <= {_NOW})"

SNOOZE_CTE = f"""
    SELECT m.chat_id,
           SUM({_SNZ} AND tr.archived_at IS NULL)                   AS opensnz_all,
           SUM(m.from_me = 0 AND {_SNZ} AND tr.archived_at IS NULL) AS opensnz_in,
           SUM({_SNZ})                                              AS snz_all,
           SUM(m.from_me = 0 AND {_SNZ})                            AS snz_in,
           MIN(CASE WHEN {_SNZ} THEN tr.snoozed_until END)          AS wake_all,
           MIN(CASE WHEN m.from_me = 0 AND {_SNZ}
                    THEN tr.snoozed_until END)                      AS wake_in,
           MAX(CASE WHEN {_LAPSED} THEN tr.snoozed_until END)       AS woke_all,
           MAX(CASE WHEN m.from_me = 0 AND {_LAPSED}
                    THEN tr.snoozed_until END)                      AS woke_in
      FROM message_triage tr JOIN messages m ON m.msg_id = tr.msg_id
     WHERE tr.snoozed_until IS NOT NULL AND {_V}
     GROUP BY m.chat_id
"""


def _half(a: str, b: str, cs: str, sn: str | None = None) -> str:
    """Pick the incoming-only or the all-rows counter.

    Same rule as triage_sql: Incoming messages are what counts as activity,
    EXCEPT in a chat where nobody else has ever spoken (notes-to-self), where my
    own messages are. `n_in > 0` is that test, evaluated once per chat instead of
    once per message."""
    t = f"{sn}.{a}" if sn else f"{cs}.{a}"
    f = f"{sn}.{b}" if sn else f"{cs}.{b}"
    return f"(CASE WHEN {cs}.n_in > 0 THEN {t} ELSE {f} END)"


def n_open_sql(cs: str = "cs", sn: str = "sn") -> str:
    """How many of this chat's activity messages are neither archived nor under
    an open snooze: The badge on an un-threaded chat."""
    return (f"({_half('unarch_in', 'unarch_all', cs)} - "
            f"COALESCE({_half('opensnz_in', 'opensnz_all', cs, sn)}, 0))")


def archived_sql(cs: str = "cs") -> str:
    """SQL boolean: Nothing left in this chat to read."""
    return f"({_half('unarch_in', 'unarch_all', cs)} = 0)"


def snoozed_sql(cs: str = "cs", sn: str = "sn") -> str:
    """SQL boolean: Hidden right now, and it is a snooze rather than an archive
    doing it, so it comes back by itself."""
    return (f"({n_open_sql(cs, sn)} = 0 "
            f"AND COALESCE({_half('snz_in', 'snz_all', cs, sn)}, 0) > 0)")


def wake_at_sql(cs: str = "cs", sn: str = "sn") -> str:
    """When this chat wakes: The EARLIEST open snooze on its activity, NULL if
    none. That mark waking is what puts the chat back in the list."""
    return _half("wake_in", "wake_all", cs, sn)


def woke_at_sql(cs: str = "cs", sn: str = "sn") -> str:
    """When this chat last woke on its own, or NULL: What re-sorts it to THAT
    time rather than letting it sink back to its old last-message slot."""
    return _half("woke_in", "woke_all", cs, sn)


def shown_ts_sql(cs: str = "cs") -> str:
    """When the chat last moved, as the ROW is allowed to say it: The ts of the
    newest message the conversation will actually open on.

    The conversation drops muted threads outright, then hides what you have
    marked done while anything is still open and shows the lot once nothing is
    (server._ScopeState). So the two arms are the two states it can be in, and
    `open_ts IS NULL` is exactly "nothing left open here", which is what turns
    the lens off. A row reading the raw newest message instead dated itself, and
    previewed itself, off a message the drill-down would not show: "5 days" over
    a chat whose last open message was a year old, and again "5 days" over a
    thread the reader had muted.

    Snooze is deliberately absent, unlike everywhere else here. A chat a snooze
    hides is not in the list to have a date, and one where a snooze covers only
    some messages is rare enough to leave dating itself off one of them."""
    return f"COALESCE({cs}.open_ts, {cs}.feed_ts)"

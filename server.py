#!/usr/bin/env python3
"""FastAPI backend for the unthread web app.

Single-user, local, over unthread.db. Serves the React UI's data under /api:
chats, interests, per-thread message drill-down, and message media. Re-running
the pipeline (analyze.sh / refine.sh) re-cuts the threads, so it immediately
changes what the app shows. Read-only over the analysis data. Its triage state
(archive/snooze) lives in message_triage,
marked PER MESSAGE so re-threading can't move or lose it: See the predicates and
/archive endpoints below.

Run (local dev, no Google login: See config.AUTH_ENABLED):
    UNTHREAD_REQUIRE_AUTH=0 uv run uvicorn server:app --port 8770 --reload
    # DB override: UNTHREAD_DB=/path/to/unthread.db uv run uvicorn server:app ...
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import quote

from typing import AsyncIterator, NamedTuple, Optional

import aiosqlite
import httpx
from fastapi import (
    Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile,
)
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

import re
import time
import unicodedata

import asyncio

import numpy as np

import ask
import chat_stats
import emoji_stats
from db_write import write_tx
import push
import search
import send_outbox
import thread_qa
import triage_sql
from api.models import (
    AppFeedbackIn, AskAnswer, AskCitation, AskIn, ChatCard, ChatMessages, ChatPage,
    Counts, FeedbackIn,
    HitCard,
    InterestCard, InterestDetail, InterestIn, InterestPage, InterestTerm,
    MessageOut, MsgIdsIn, NotifyItem, NotifyPage, PersonHit, PersonHitPage,
    PushEndpointIn, PushSubscriptionIn,
    ReactionOut, SaveIn, SaveOut,
    SavedPage, SearchHit, SearchLine,
    SearchPage, SnoozeIn, SnoozedPage, Stats, ThreadCard,
    ThreadAnswer, ThreadAskIn, ThreadDetail, ThreadFlagIn, ThreadPage,
)
from auth import (
    bootstrap_operator,
    create_db_and_tables,
    current_active_user,
    include_auth_routes,
)
from config import (
    ASK_EFFORT, ASK_MODEL, ASK_REWRITE_EFFORT, ASK_REWRITE_MODEL, AUTH_ENABLED,
    BRIDGE_PAIR_URL, DB_BUSY_TIMEOUT_S, DEFAULT_DB, DISENTANGLE_MODEL, EMBED_DIM,
    EMBED_MODEL, IMAGE_MODEL, INTEREST_BUDGET_SEC, INTEREST_CIRCUIT_TRIP,
    INTEREST_FIRST_PASS, INTEREST_MODEL, INTEREST_PREVIEW, LABEL_RPM,
    MEDIA_CACHE_DIR, MEDIA_MAX_AGE_DAYS, MEDIA_ROOT,
    SEARCH_QUERY_TASK, SEARCH_RERANK_MODEL, SEARCH_RERANK_N,
    SEND_IMAGE_MAX_BYTES, SEND_OUTBOX_DIR, SUMMARY_MODEL, THREAD_QA_MODEL,
    TRANSCRIBE_MODEL,
    check_auth_config,
)
import genai_json
import genai_usage
import llm_provider
from genai_budget import RunBudget
from rate_limit import RateLimiter

DB_PATH = os.environ.get("UNTHREAD_DB", str(DEFAULT_DB))
_WEB_DIST = Path(__file__).resolve().parent / "web" / "dist"

# Auth wall. When AUTH_ENABLED (the default) every /api data route requires the
# logged-in operator. /api/health stays open for uptime checks. With the dev
# opt-out UNTHREAD_REQUIRE_AUTH=0 this is [] and the app is open. Applied via
# each route's `dependencies=`.
_AUTH_DEPS = [Depends(current_active_user)] if AUTH_ENABLED else []

# Body expression reused across queries (text, falling back to caption).
_BODY = triage_sql.BODY

# The triage predicates, shared with the WhatsApp write-back so the two can't
# disagree about whether a chat is still open. See triage_sql.py.
_MARK_SNOOZED = triage_sql.MARK_SNOOZED
_MSG_ARCHIVED = triage_sql.MSG_ARCHIVED
_MSG_HIDDEN = triage_sql.MSG_HIDDEN
_open_sql = triage_sql.open_sql
_scope_has_snooze = triage_sql.scope_has_snooze
_snooze_until_sql = triage_sql.snooze_until_sql

# Whose message is this, in the name I know them by. Two joins and one COALESCE,
# in the order WhatsApp itself prefers:
#
#   1. the address book, keyed by the author's JID (messages.sender_jid).
#   2. The address book, keyed by messages.sender, which is a bare id on the
#      rows where the sender was never named at all.
#   3. messages.sender as stored, which is the PUSH NAME: What the sender calls
#      themselves ("bea"), not what I call them ("Barbara Mockson").
#
# 3 alone was the whole rule until 2026-08-13, so 37,938 incoming messages from
# 3,066 senders showed a push name while the address book held a real name. Both
# joins are needed: sender_jid is NULL on old iOS rows, and `sender` is a name
# rather than an id on most rows, so neither one covers the corpus by itself.
def _bare_jid_sql(col: str) -> str:
    """SQL for a JID's bare id (`<digits>` out of `<digits>@lid`), NULL when the
    value carries no '@' at all. That is contacts.jid_key, so it is what a name
    lookup joins on. The NULL case is real: The backup path stores a reaction's
    own key id in the actor column, and it names nobody."""
    return (f"CASE WHEN instr({col}, '@') > 0 "
            f"THEN substr({col}, 1, instr({col}, '@') - 1) END")


def _sender_joins(m: str = "m", jid: str = "cj", push: str = "ct") -> str:
    """The contact joins `_sender_name_sql` reads, for message alias `<m>`."""
    bare = f"substr({m}.sender_jid, 1, instr({m}.sender_jid, '@') - 1)"
    return (f"LEFT JOIN contacts {push} ON {push}.jid_key = {m}.sender "
            f"LEFT JOIN contacts {jid} ON {jid}.jid_key = {bare} ")


def _sender_name_sql(m: str = "m", jid: str = "cj", push: str = "ct") -> str:
    """SQL for a message's author name. NULL when nothing names them: Callers
    add their own last resort (the chat's own name, 'Unknown')."""
    return (f"COALESCE(NULLIF({jid}.name, ''), NULLIF({push}.name, ''), "
            f"NULLIF({m}.sender, ''))")


# Per-thread aggregate subqueries, shared by the chat- and thread-detail
# endpoints. Correlated on threads alias `t`, so they evaluate per returned page
# row only.
#
# Each takes an `extra` predicate that narrows them to a SUBSET of the thread's
# messages. Only one caller passes it: The conversation feed, which has a lens
# (see _thread_card_select), and it defaults to the whole thread everywhere else.
def _n_senders(extra: str = "") -> str:
    """SQL: How many people speak in thread `t`, me counted as one of them."""
    return f"""
    (SELECT COUNT(DISTINCT m.sender) FROM messages m
       WHERE m.thread_id = t.thread_id AND m.from_me = 0
             AND m.sender IS NOT NULL{extra})
  + (SELECT EXISTS(SELECT 1 FROM messages m
       WHERE m.thread_id = t.thread_id AND m.from_me = 1{extra}))
"""


_N_SENDERS = _n_senders()
_PREVIEW = f"""
    (SELECT {_BODY} FROM messages m
       WHERE m.thread_id = t.thread_id AND {_BODY} IS NOT NULL
       ORDER BY m.ts, m.msg_id LIMIT 1)
"""


def _top_senders(extra: str = "") -> str:
    """SQL: 3 participants of the thread as a single char(31)-joined string, each
    entry prefixed '1'/'0' for "highlight this one" (_split_senders unpacks it).
    Name resolution mirrors the message query (contacts, else raw sender, 'You'
    for me).

    Me first, then my phone address book, then most-messages-first. Whoever talks
    most is the thread's shape, but that is not why I would read it: By talk
    volume alone a group's three loudest strangers crowd out the one person on
    the card I recognise. And the strongest claim of all is that I answered in
    there myself: A thread I am already in is mine to finish, whoever else is in
    it. So the prefix marks both of those ranks and the order tells them apart.
    `vip` says an address-book person is in there: This says who."""
    return f"""
    (SELECT group_concat(CASE WHEN me = 1 OR book = 1 THEN '1' ELSE '0' END
                         || who, char(31)) FROM (
        SELECT CASE WHEN m.from_me = 1 THEN 'You'
                    ELSE COALESCE({_sender_name_sql()}, 'Unknown') END AS who,
               MAX(m.from_me) AS me,
               MAX(CASE WHEN m.from_me = 0
                             AND (ct.source = 'addressbook'
                                  OR cj.source = 'addressbook') THEN 1
                        ELSE 0 END) AS book,
               COUNT(*) AS c
        FROM messages m {_sender_joins()}
        WHERE m.thread_id = t.thread_id{extra}
        GROUP BY who ORDER BY me DESC, book DESC, c DESC, who LIMIT 3))
"""


def _split_senders(joined: str | None) -> tuple[list[str], list[str]]:
    """Unpack _top_senders: (every name, just the highlighted ones)."""
    parts = joined.split("\x1f") if joined else []
    return [p[1:] for p in parts], [p[1:] for p in parts if p[0] == "1"]


_TOP_SENDERS = _top_senders()


def _vip(extra: str = "") -> str:
    """SQL boolean: Does someone from my phone address book speak in thread `t`?

    Deliberately NOT "someone we have a name for". Push names cover most of the
    archive, so that would badge nearly every thread and say nothing. The address
    book is the one contacts source that records a choice I made (contacts.py
    ranks it first for exactly that reason), which is what makes it a relevance
    signal rather than a fact about our name resolution.

    Both id spaces, like every other sender lookup here: WhatsApp re-addresses
    people by LID, so `sender` and the bare `sender_jid` disagree about who a
    message is from often enough that matching one alone misses most of them
    (387 threads vs 2112 on the real archive)."""
    return f"""
    EXISTS(SELECT 1 FROM messages m {_sender_joins()}
             WHERE m.thread_id = t.thread_id AND m.from_me = 0{extra}
                   AND (ct.source = 'addressbook' OR cj.source = 'addressbook'))
"""


# WhatsApp-native unread, projected onto messages (chats.wa_unread_count → the
# last N incoming msgs, see api/ingest.py). Correlated per page row, threads
# alias `t`.
_THREAD_UNREAD = (
    "(SELECT COUNT(*) FROM messages m "
    "WHERE m.thread_id = t.thread_id AND m.wa_unread = 1)"
)

# "Visible" message = one the thread view actually renders: The predicate every
# count, card and list filters on, so they all agree with what you see. Defined in
# triage_sql.py (the write-back needs the same one).
_VISIBLE_MSG = triage_sql.VISIBLE_MSG


def _thread_visible(alias: str = "t", extra: str = "") -> str:
    """SQL: How many messages of thread `<alias>` the UI would actually render."""
    return (f"(SELECT COUNT(*) FROM messages m "
            f"WHERE m.thread_id = {alias}.thread_id AND {_VISIBLE_MSG}{extra})")


_THREAD_VISIBLE = _thread_visible()

# The three chat-list queries below read their per-chat facts from `chat_stats`
# instead of recomputing them (see chat_stats.py). Everything thread-scoped, and
# the WhatsApp read-state write-back, still evaluate the predicates live,
# doctor.py asserts the two agree.
_CS_JOIN = ("JOIN chat_stats cs ON cs.chat_id = c.chat_id "
            "LEFT JOIN sn ON sn.chat_id = c.chat_id")
_CS_WITH = f"WITH sn AS MATERIALIZED ({chat_stats.SNOOZE_CTE})"

def _pinned_sql(alias: str = "c") -> str:
    """SQL boolean: Is the chat pinned? A pin made here and not yet confirmed
    by WhatsApp wins (see db/schema.sql chats.pin_wish)."""
    return f"COALESCE({alias}.pin_wish, {alias}.wa_pinned, 0)"


# The ts the chat row shows, previews and sorts by. Not the raw newest message:
# the newest one the drill-down will actually show. See chat_stats.shown_ts_sql.
_SHOWN_TS = chat_stats.shown_ts_sql()

# The message the row's preview line shows: The same one _SHOWN_TS dated the row
# off, so the age and the line describe one message instead of two.
#
# Mine count. The line skipped them for two days (2026-09-19 to 2026-09-21):
# Writing the newest message in a chat then left the row quoting an older one
# from somebody else, which reads as a row that has not caught up.
#
# It must sit BEFORE the threads fan-out in the FROM list, or the subquery is
# evaluated once per (chat × thread) row instead of once per chat.
#
# The walk back from the anchor is a seek, not a scan: chat_id is an equality and
# ts is the next column of ix_msg_chat_ts, so the index is already in the order
# this wants and stops on the first row that survives the filters. That is the
# anchor's own row whenever the filters below agree with what picked it.
#
# `< _SHOWN_TS + 1` rather than `<= _SHOWN_TS`, because _SHOWN_TS is built with
# CAST(ts AS INTEGER) while ~2% of rows store ts as a REAL: The plain form would
# cut the anchor second itself off on exactly those chats. The bound is what
# keeps the preview inside what the drill-down shows.
#
# The two filters under it repeat what picked the anchor. Muted is unconditional
# (the chat never shows those). Archived lifts once the chat has nothing open
# left and the drill-down is showing its whole history again. That is
# chat_stats.archived_sql, not `open_ts IS NULL`: open_ts is a from_me-blind MAX
# that my own unarchived reply kept non-NULL, which held the filter on over a
# chat with nothing left to read.
_PREVIEW_JOIN = f"""
        LEFT JOIN messages pm ON pm.msg_id = (
            SELECT m.msg_id FROM messages m
             WHERE m.chat_id = c.chat_id
               AND {triage_sql.VISIBLE_MSG}
               AND m.ts < {_SHOWN_TS} + 1
               AND NOT {triage_sql.msg_thread_muted()}
               AND (NOT {triage_sql.MSG_ARCHIVED} OR {chat_stats.archived_sql()})
             ORDER BY m.ts DESC, m.msg_id DESC LIMIT 1)
        {_sender_joins("pm", "pcj", "pct")}"""

# A preview is one clamped line, so shipping a 4660-character message (the
# archive's longest) to render ~60 of it is pure payload: /api/chats returns
# every chat in one response.
_PREVIEW_CHARS = 200

# A triage write commits within milliseconds, so this bounds what a chat-list
# read can lose waiting on one. See _settle_chat_stats.
_SETTLE_WAIT_S = 0.2


async def _refresh_chat_stats() -> None:
    """Settle the flagged chats. NO transaction of its own: The caller owns one,
    which is the whole point: A write that flags a chat must publish the recompute
    in the SAME commit as the write itself (see _archive_msgs)."""
    db = app.state.db
    await db.execute(chat_stats.REFRESH)
    await db.execute(chat_stats.PRUNE)
    await db.execute(chat_stats.CLEAR)


async def _settle_chat_stats() -> None:
    """Bring `chat_stats` up to date if any write flagged a chat.

    The safety net for writes that do NOT settle themselves: The out-of-process
    pipeline, and live ingest (which publishes an SSE bump, so a response that
    missed it is refetched a beat later anyway). Triage writes settle THEMSELVES,
    because this cannot be relied on to run in time: The dirty check below and
    the caller's own query are two separate awaits on a shared connection, so a
    write that commits between them is read with stats that predate it, and a
    triage gesture emits no bump, so nothing asks again. See _archive_msgs.

    A write on a read path, so it is guarded twice: The dirty check is 2us and
    short-circuits the common case, and a failure here serves slightly stale
    counts rather than a 500. The rollback is not optional: This connection is
    shared by every request, and a write left in an open transaction poisons it
    for everyone (see log_actions)."""
    db = app.state.db
    async with db.execute(chat_stats.DIRTY_GUARD) as cur:
        if not (await cur.fetchone())[0]:
            return
    # The write lock, as in write_tx, but bounded and swallowing: A write can sit
    # in busy_timeout behind the pipeline for 30s while holding it, and a read
    # path must not wait that long. Until every write took this lock, the settle
    # ran INSIDE a triage write's open transaction and its rollback discarded
    # that write's marks while it still answered 200 (2026-10-16).
    try:
        await asyncio.wait_for(app.state.write_lock.acquire(), _SETTLE_WAIT_S)
    except TimeoutError:
        logger.info("chat_stats settle deferred (another write in flight), "
                    "serving stale counts")
        return
    try:
        await db.execute("BEGIN IMMEDIATE")
        await _refresh_chat_stats()
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning("chat_stats refresh failed; serving stale chat counts",
                       exc_info=True)
    finally:
        app.state.write_lock.release()


def _status_chat_sql(col: str = "c.chat_id") -> str:
    """SQL boolean: Is `col` a WhatsApp status-update pseudo-chat, not a real
    conversation? Two addressings exist and BOTH must match: The classic
    `<phone>@status` and, as WhatsApp migrates to LIDs, `<lid>@lid.status`. This
    used to test `LIKE '%@status'` only, so a LID-addressed status feed showed up
    in the chat list as if it were a person messaging you.

    Matching on the whole id ending in `status` (rather than enumerating the two
    forms) keeps a third addressing from slipping through the same way: A JID's
    server part is always the tail of the string, and no real chat server,
    s.whatsapp.net, g.us, lid, broadcast, newsletter: Ends in `status`."""
    return f"{col} LIKE '%status'"


def _thread_card(r) -> "ThreadCard":
    """Build a ThreadCard from a row, splitting the joined top_senders string."""
    d = dict(r)
    names, book = _split_senders(d.pop("top_senders", None))
    return ThreadCard(**d, top_senders=names, vip_senders=book)


def _chat_name_sql(alias: str = "c") -> str:
    """SQL for a chat's display title. Uses chats.name when it is a real name. For
    a 1:1 otherwise falls back to the contact keyed by the chat's bare id, the
    same name /api/contacts holds. A live-bridge-first 1:1 chat is born name=null
    (only history-sync and phone backups carry a chat name) yet the contact name is
    usually already in `contacts` (bridge pushContacts at connect), so without this
    the title renders the raw JID and the 1:1 sender resolves to 'Unknown' until a
    backup names it. Groups (@g.us) never resolve to a single contact. The bare id
    is the chat_id up to '@' (== contacts.jid_key: Bare digits, phone or LID).

    "A real name" excludes the chat's OWN NUMBER: History sync names a 1:1 after
    its formatted phone number ("+41 78 000 00 93") when the linked device has no
    name for it, and that placeholder overwrote 80 chats' real names before
    ingest.py started rejecting it. Treating it as absent here restores those
    titles from `contacts` with no data migration, and keeps working for any row
    written before the ingest guard shipped."""
    bare = f"substr({alias}.chat_id, 1, instr({alias}.chat_id, '@') - 1)"
    # Strip the formatting WhatsApp puts in a displayed number. What's left is
    # compared against the chat's own bare id.
    digits = alias + ".name"
    for ch in ("+", " ", "-", "(", ")"):
        digits = f"replace({digits}, '{ch}', '')"
    return (
        f"COALESCE(NULLIF(CASE WHEN {digits} <> {bare} THEN {alias}.name END, ''), "
        f"CASE WHEN {alias}.chat_id NOT LIKE '%@g.us' THEN "
        f"(SELECT cn.name FROM contacts cn WHERE cn.jid_key = {bare} "
        f"AND cn.name <> '') END, "
        f"NULLIF({alias}.name, ''))"
    )


# ------------------------------------------------------------------- triage --
# Archive and snooze are recorded PER MESSAGE, in message_triage: A gesture marks
# every message it covers, and a thread/chat is listed while it still holds an
# unmarked message. There is no watermark and no timestamp comparison: See
# db/schema.sql message_triage for why (thread identity is derived and re-cut on
# every refine, so any thread-keyed marker either drifts onto messages it never
# covered or is lost entirely, both silently un-archived things).
#
# All four predicates below are the same shape: "does this scope still hold a
# message that counts as activity and carries no mark?"

def _chat_archived_sql(alias: str = "c") -> str:
    """SQL boolean: Is chat `<alias>` archived, nothing left in it to read?"""
    return f"NOT {_open_sql('chat_id', alias, _MSG_ARCHIVED)}"


def _chat_snoozed_sql(alias: str = "c") -> str:
    """SQL boolean: Is chat `<alias>` currently snoozed? Hidden right now, and it
    is a snooze rather than an archive that's hiding it, so it comes back by
    itself when the window passes."""
    return (f"(NOT {_open_sql('chat_id', alias)} "
            f"AND {_scope_has_snooze('chat_id', alias)})")


def _archived_sql(alias: str = "t") -> str:
    """SQL boolean: Is thread `<alias>` archived, nothing left in it to read?

    Mutually exclusive with `_thread_snoozed_sql` by construction, so the two
    badges can't both light up."""
    return f"NOT {_open_sql('thread_id', alias, _MSG_ARCHIVED)}"


def _thread_snoozed_sql(alias: str = "t") -> str:
    """SQL boolean: Is thread `<alias>` currently snoozed? See _chat_snoozed_sql."""
    return (f"(NOT {_open_sql('thread_id', alias)} "
            f"AND {_scope_has_snooze('thread_id', alias)})")


class _ScopeState(NamedTuple):
    """What the triage marks say about one scope, in the two ways a caller asks.

    `cutoff`: The newest ts a hide covers, or None if nothing there is hidden,
    or everything is. Drives the "showing only what arrived since you archived
    this" view: Non-None means the scope is RESURFACED (some activity hidden,
    some not), and the value is where the client draws the divider. None when the
    whole scope is still archived, so opening it deliberately shows the full
    history.

    `has_open`: Is anything here still to deal with. The same question the lists
    answer with triage_sql.open_sql, so a chat that has dropped off the list and
    the conversation you are standing in agree about whether it is done.
    """
    cutoff: int | None
    has_open: bool


async def _scope_state(scope: str, params: tuple) -> _ScopeState:
    """Read both triage answers for `scope` (a WHERE fragment over alias `m`)."""
    async with app.state.db.execute(
        f"SELECT MAX(CASE WHEN {_MSG_HIDDEN} THEN CAST(m.ts AS INTEGER) END), "
        f"       SUM(CASE WHEN {_MSG_HIDDEN} THEN 0 ELSE 1 END) "
        f"FROM messages m "
        f"WHERE {scope} AND {_VISIBLE_MSG} AND m.from_me = 0", params) as cur:
        hidden_through, n_open = await cur.fetchone()
    if n_open is not None:
        cutoff = hidden_through if hidden_through is not None and n_open else None
        return _ScopeState(cutoff, bool(n_open))
    # SUM over no rows is NULL, so we are here exactly when nobody else speaks in
    # this scope: A notes-to-self chat, where my own messages are the activity
    # (triage_sql._over_activity). Rare enough to pay for with a second pass, so
    # the common path stays one scan. No cutoff: A scope that never resurfaces
    # has no divider to draw.
    async with app.state.db.execute(
        f"SELECT EXISTS (SELECT 1 FROM messages m "
        f"WHERE {scope} AND {_VISIBLE_MSG} AND NOT {_MSG_HIDDEN})", params) as cur:
        (has_open,) = await cur.fetchone()
    return _ScopeState(None, bool(has_open))


# Mute lives in triage_sql now that chat_stats reads it too (a chat row must not
# date itself off a muted thread). Same predicates, one definition.
_muted_sql = triage_sql.thread_muted
_msg_thread_muted = triage_sql.msg_thread_muted


def _thread_chat_threaded(alias: str = "t") -> str:
    """SQL boolean: Is thread `<alias>`'s chat still a threaded chat?

    Threading eligibility can be revoked (scope.py: A group flips to announce-only,
    or its speaker count is re-derived downward), and de-scoping deliberately does
    NOT delete the threads it already built: That would throw away archive/snooze
    state keyed per thread, for a decision that can reverse. So the rows outlive
    the eligibility and this is what stops them being listed. Correlated on the
    chats PK, so it needs no join at the call site."""
    return (f"EXISTS (SELECT 1 FROM chats c_ts WHERE c_ts.chat_id = {alias}.chat_id "
            f"AND c_ts.in_scope = 1)")


def _listed_sql(alias: str = "t") -> str:
    """SQL boolean: Does thread `<alias>` belong in a default list? The single
    definition of "listable", and the only correct test: Every list, every card
    count and every badge must agree on it or they contradict each other.

    Three halves: It still holds something the user hasn't dealt with
    (`_open_sql`, which is false for a thread with nothing to render at all,
    that's what keeps ghost threads, orphan rows and all-system threads off the
    chat cards), its chat is still threaded (`_thread_chat_threaded`), and it
    isn't muted (`_muted_sql`).

    Mute rides here rather than at each call site so one gesture drops the thread
    out of every list, count and badge at once: Including the chat card's
    unread-threads number, which is what makes a fully-muted chat leave the chat
    list instead of drilling in empty. The conversation feed is the one list that
    can't use this predicate (it selects messages, not threads) and carries mute
    itself via `_msg_thread_muted`."""
    return (f"({_open_sql('thread_id', alias)} AND {_thread_chat_threaded(alias)} "
            f"AND NOT {_muted_sql(alias)})")


# The writable tables the app owns. Created here so the server works even against
# a DB that predates a feature (migrate.py adds them too, from schema.sql).
# Per-message archive/snooze marks: The app's whole triage model. See
# db/schema.sql message_triage and the predicates above.
_TRIAGE_DDL = (
    """
CREATE TABLE IF NOT EXISTS message_triage (
  msg_id        INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  archived_at   INTEGER,
  snoozed_until INTEGER
)
""",
    "CREATE INDEX IF NOT EXISTS ix_triage_archived ON message_triage(archived_at) "
    "WHERE archived_at IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_triage_snoozed ON message_triage(snoozed_until) "
    "WHERE snoozed_until IS NOT NULL",
)

# Muted threads, keyed by threads.stable_key. No foreign key on purpose: Thread
# rows are upserted by every pipeline run and a mute has to outlive them. See
# db/schema.sql thread_mutes.
_THREAD_MUTES_DDL = """
CREATE TABLE IF NOT EXISTS thread_mutes (
  stable_key TEXT PRIMARY KEY,
  muted_at   INTEGER NOT NULL
)
"""

# Saved/bookmarked messages (the "Saved" view). See db/schema.sql.
_SAVED_STATE_DDL = """
CREATE TABLE IF NOT EXISTS saved_messages (
  msg_id   INTEGER PRIMARY KEY REFERENCES messages(msg_id) ON DELETE CASCADE,
  saved_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
)
"""

# WhatsApp read-state write-back ledger (archive/snooze → mark read in WhatsApp,
# snooze wake → mark unread). Fire-once per triage event. See db/schema.sql and
# docs/wa-readstate-writeback.md.
_WA_STATE_SYNC_DDL = """
CREATE TABLE IF NOT EXISTS wa_state_sync (
  chat_id    TEXT NOT NULL,
  action     TEXT NOT NULL CHECK (action IN ('read','unread')),
  event_ts   INTEGER NOT NULL,
  status     TEXT NOT NULL,
  attempts   INTEGER NOT NULL DEFAULT 0,
  detail     TEXT,
  updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  PRIMARY KEY (chat_id, action, event_ts)
)
"""

# Outbound send queue: User-composed messages/reactions for the bridge to send on
# the live WhatsApp account (q/r/a). A real queue (unlike wa_state_sync). Fire-once
# via action_id + deterministic wa message id. See db/schema.sql, docs/wa-send.md.
_WA_SEND_QUEUE_DDL = (
    """
CREATE TABLE IF NOT EXISTS wa_send_queue (
  action_id          TEXT PRIMARY KEY,      -- UUID minted by the web app
  chat_id            TEXT NOT NULL,
  kind               TEXT NOT NULL
                     CHECK (kind IN ('text','reply','react','edit','image')),
  body               TEXT NOT NULL,         -- the text, or an image's caption
  target_stanza_id   TEXT,
  target_participant TEXT,
  target_from_me     INTEGER,
  target_body        TEXT,
  -- 'image' only: the pasted bytes, parked under MEDIA_CACHE_DIR/outbox until the
  -- bridge has fetched and sent them (then deleted on the ack). Not in the queue
  -- row itself: A few MB of BLOB per send would sit in the hot archive DB.
  media_path         TEXT,
  media_mime         TEXT,
  send_at            INTEGER,
  status             TEXT NOT NULL DEFAULT 'pending',
  attempts           INTEGER NOT NULL DEFAULT 0,
  detail             TEXT,
  created_at         INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  updated_at         INTEGER NOT NULL DEFAULT (strftime('%s','now'))
)
""",
    "CREATE INDEX IF NOT EXISTS ix_send_pending ON wa_send_queue(created_at) "
    "WHERE status = 'pending'",
)

# No basicConfig: Uvicorn owns the root handler, so this just rides its journal
# output (see the systemd unit's StandardOutput=journal).
logger = logging.getLogger("unthread")

# Audit trail of every triage action the user takes (archive/snooze/save/send/
# react). Write-only history, never read by the app itself: It exists so
# "why did this archived chat come back?" is answerable after the fact instead of
# a guess. Without it, the only evidence a hide ever happened is the marker the
# next action overwrites. See _log_action and `ut actions`.
_ACTION_LOG_DDL = (
    """
CREATE TABLE IF NOT EXISTS action_log (
  id       INTEGER PRIMARY KEY,
  ts       INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  method   TEXT NOT NULL,
  path     TEXT NOT NULL,
  status   INTEGER,
  ms       INTEGER,
  detail   TEXT              -- JSON, set by the endpoint via request.state
)
""",
    "CREATE INDEX IF NOT EXISTS idx_action_log_ts ON action_log(ts DESC)",
)

# Why a notification appeared, from both ends. See db/schema.sql push_log: The
# rules that decide whether one is drawn, redrawn or suppressed run in the
# service worker, and until this existed the only observable half was the send.
_PUSH_LOG_DDL = (
    """
CREATE TABLE IF NOT EXISTS push_log (
  id     INTEGER PRIMARY KEY,
  ts     INTEGER NOT NULL DEFAULT (strftime('%s','now')),
  side   TEXT NOT NULL CHECK (side IN ('server','worker')),
  kind   TEXT NOT NULL,
  device TEXT,
  detail TEXT
)
""",
    "CREATE INDEX IF NOT EXISTS idx_push_log_ts ON push_log(ts DESC)",
)

# Mutating paths NOT worth logging: The ingest surface is the bridge posting every
# few seconds, which would bury the handful of rows that matter (and it already
# has its own ledgers), and the worker's push report is a log writing to a log.
# Everything else mutating under /api is a user action.
_ACTION_LOG_SKIP = ("/api/ingest", "/api/push/debug")

# Above this, a request is slow enough to be worth a line in the journal. The app
# had NO timing signal at all: uvicorn's access log carries method/path/status but
# not duration, and action_log times only mutations, so a slow READ (the whole
# chat list, an interest feed) left no trace anywhere. 750ms is roughly where a
# tap stops feeling immediate.
_SLOW_REQUEST_MS = int(os.environ.get("UNTHREAD_SLOW_REQUEST_MS", "750"))

# Requests that are SUPPOSED to take forever, so a duration says nothing about
# them: The SSE stream is open for an hour by design.
_SLOW_LOG_SKIP = ("/api/events",)


# ---------------------------------------------------------------- live events --
# Server-sent events push a lightweight "changed" bump to connected browsers when
# new content lands (message/reaction ingest), so the SPA refetches live instead
# of polling. Single uvicorn worker (see the systemd unit), so an in-memory set of
# per-subscriber asyncio queues reaches every open tab: No external broker.


class EventHub:
    """In-process fan-out for SSE. publish() never blocks or raises: A slow/full
    subscriber just drops the bump, and the client reconciles with a full refetch
    on its next event or on reconnect (see web/src/lib/useLiveEvents.ts), so a
    dropped bump only delays an update, never loses it."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event: dict) -> None:
        # Synchronous (no await), so it runs atomically vs. subscribe/unsubscribe.
        for q in self._subs:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


class ReaderPool:
    """A few READ-ONLY connections, so one slow read cannot stall the whole app.

    aiosqlite gives a connection its own thread and runs that connection's
    statements one at a time. With every request sharing ONE connection, they all
    queued behind each other: An interest page issuing ~100 sequential queries
    (see _run_messages) held up the media and the refetches that same page had
    already fired in parallel. WAL allows any number of concurrent readers, so
    the answer is more reader connections rather than fewer queries.

    WRITES STAY on app.state.db, and that is an invariant, not a simplification:
    chat_stats must be recomputed in the same commit as the write that dirtied it
    (see _archive_msgs). These connections are opened mode=ro, so a write that
    strays here fails loudly instead of quietly landing outside that commit.

    Borrowers inherit the `async with db.execute(...)` rule the shared connection
    already lives under: A cursor left open pins this connection to its WAL
    snapshot until the cursor is dropped, and here that would show up as ONE
    reader serving stale rows now and then, which is harder to spot than the
    whole app doing it. stale_idle() is the detector for that."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._all: list[aiosqlite.Connection] = []
        self._free: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        self._versions: dict[aiosqlite.Connection, int] = {}

    async def open(self) -> None:
        for _ in range(self._size):
            conn = await aiosqlite.connect(f"file:{DB_PATH}?mode=ro", uri=True,
                                           timeout=DB_BUSY_TIMEOUT_S)
            conn.row_factory = aiosqlite.Row
            self._all.append(conn)
            self._free.put_nowait(conn)

    async def close(self) -> None:
        for conn in self._all:
            await conn.close()

    @asynccontextmanager
    async def borrow(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = await self._free.get()
        try:
            yield conn
        finally:
            self._free.put_nowait(conn)

    async def stale_idle(self) -> int:
        """How many idle connections still hold the data_version they had at the
        last call. Call it only after another connection committed: Then a fresh
        connection's value has moved, and a pinned one's has not."""
        # Taken all at once, so a connection returned mid-check is not read twice.
        idle = []
        while not self._free.empty():
            idle.append(self._free.get_nowait())
        stale = 0
        try:
            for conn in idle:
                version = await _data_version(conn)
                stale += self._versions.get(conn) == version
                self._versions[conn] = version
        finally:
            for conn in idle:
                self._free.put_nowait(conn)
        return stale


async def _data_version(db: aiosqlite.Connection) -> int:
    async with db.execute("PRAGMA data_version") as cur:
        return (await cur.fetchone())[0]


# How often to look for commits from other processes. A maint run's results
# reach open tabs at most twice this late.
_EXTERNAL_COMMIT_POLL_S = 5


async def _check_external_commits(
        app: FastAPI, last: int, moved: bool) -> tuple[int, bool]:
    """One poll. Takes and returns the data_version and whether it moved on the
    poll before. Publishes an "external" event on the first poll that finds no
    new commit after one that did, so a run that commits for minutes refetches
    open tabs once, at its end.

    PRAGMA data_version moves only on a commit by ANOTHER connection, so this
    fires for the pipeline (analyze, refine, interests), the transcripts and the
    judge pass, which write through their own connections. Writes on this
    connection publish their own events."""
    version = await _data_version(app.state.db)
    if version != last:
        return version, True
    if moved:
        app.state.events.publish({"type": "external"})
        # "May": A commit that lands while the readers are read looks like a
        # pin at the next check.
        if stale := await app.state.readers.stale_idle():
            logger.warning("%d reader(s) may be pinned to a stale snapshot",
                           stale)
    return version, False


async def _watch_external_commits(app: FastAPI) -> None:
    # -1 matches no data_version, so the first poll counts as a move.
    last, moved = -1, False
    while True:
        await asyncio.sleep(_EXTERNAL_COMMIT_POLL_S)
        try:
            last, moved = await _check_external_commits(app, last, moved)
        except Exception:
            logger.exception("external commit check failed")


# Four is sized for what one reader actually does at once: A page load fires its
# list, the counts, and a handful of media in parallel. More would mostly add
# threads for the disk to serialize anyway.
READER_POOL_SIZE = int(os.environ.get("UNTHREAD_READERS", "4"))


async def reader() -> AsyncIterator[aiosqlite.Connection]:
    """Borrow a pooled read-only connection for the length of one request.

    The handle a READ endpoint should take instead of reaching for app.state.db.
    Leaving an endpoint on the write connection is safe (it just serializes with
    everything else), so this can be adopted a route at a time."""
    async with app.state.readers.borrow() as conn:
        yield conn


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Here, not at import: Pipeline scripts import server without serving it.
    check_auth_config()
    # Auth store: Ensure auth.db schema + pre-create the operator row so their
    # Google login associates by email. Cheap + idempotent. Runs even when the
    # wall is off (harmless: The tables just sit empty).
    await create_db_and_tables()
    await bootstrap_operator()

    app.state.events = EventHub()
    # Held by every write on app.state.db, from its first statement to its
    # commit (db_write.write_tx). Created here, not at import: An asyncio.Lock
    # binds to the loop it is first used on, and tests run several loops.
    app.state.write_lock = asyncio.Lock()
    # The push fan-out, handed to the ingest router the same way: It lives
    # here (it needs the notification rules) and is called from there, and a
    # direct import would close the circle.
    app.state.push_new = push_new
    # Same arrangement for reading a fresh voice note or image.
    app.state.read_new_media = read_new_media
    # ONE connection for the whole process lifetime, and since the reader pool it
    # is the WRITE connection: Reads borrow from app.state.readers instead (see
    # ReaderPool for why writes must not). It has a sharp edge worth knowing,
    # which the pooled connections inherit: In WAL mode a connection pins its
    # snapshot while a statement stays open (a cursor not closed) or a
    # transaction stays open. An out-of-process writer's commits land on disk
    # and every later read here still returns the old numbers. commit() and
    # rollback() do not release an open cursor, only dropping it does. Hence
    # every read goes through `async with db.execute(...)`, which closes its
    # cursor, every write through db_write.write_tx, and a failed request is
    # rolled back by rollback_on_error. Seen once on 2026-07-28 after a maint
    # `analyze`. _watch_external_commits logs a pinned reader.
    app.state.db = await aiosqlite.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_S)
    await app.state.db.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_S * 1000}")
    # Per-connection and OFF by default, so the 12 ON DELETE CASCADEs in the
    # schema were inert here while every other process set it. Governs only what
    # this process writes, all of it rows the reader is acting on.
    await app.state.db.execute("PRAGMA foreign_keys = ON")
    app.state.db.row_factory = aiosqlite.Row
    await app.state.db.execute(_SAVED_STATE_DDL)
    await app.state.db.execute(_WA_STATE_SYNC_DDL)
    await app.state.db.execute(_THREAD_MUTES_DDL)
    for ddl in _TRIAGE_DDL:
        await app.state.db.execute(ddl)
    for ddl in _WA_SEND_QUEUE_DDL:
        await app.state.db.execute(ddl)
    for ddl in _ACTION_LOG_DDL:
        await app.state.db.execute(ddl)
    for ddl in _PUSH_LOG_DDL:
        await app.state.db.execute(ddl)
    await app.state.db.commit()
    # Rebuild the derived chat stats from scratch, every start. 218ms, and it is
    # what makes the triggers' one blind spot survivable: A migration that
    # rebuilds a table drops its triggers silently, and `ut deploy` runs migrate
    # then restarts this service, so the rebuild lands on exactly the path where
    # drift can be introduced. See chat_stats.py.
    await app.state.db.execute("BEGIN IMMEDIATE")
    await app.state.db.execute(chat_stats.REBUILD)
    await app.state.db.execute(chat_stats.PRUNE_ALL)
    await app.state.db.execute(chat_stats.CLEAR)
    await app.state.db.commit()
    # Opened AFTER the rebuild above, so the first borrower cannot read a
    # half-rebuilt chat_stats. mode=ro needs the -shm file, which the write
    # connection has already created by now.
    app.state.readers = ReaderPool(READER_POOL_SIZE)
    await app.state.readers.open()
    watcher = asyncio.create_task(_watch_external_commits(app))
    yield
    watcher.cancel()
    # Awaited, so it is off the connections before they close.
    with suppress(asyncio.CancelledError):
        await watcher
    await app.state.readers.close()
    await app.state.db.close()


class _SelectiveGZip:
    """GZipMiddleware, minus the routes where compressing costs and returns
    nothing.

    Media bytes are already compressed (JPEG/MP4), so gzip shrinks them by
    nothing and charges ~70ms of event-loop CPU per 5MB doing it: A thread view
    opening ten images would pay that ten times, serially, ahead of every other
    request. Starlette's own exclusion list covers only text/event-stream, so the
    media route needs this. Everything else (JSON, and the SPA when this process
    serves it rather than Apache) still goes through."""

    def __init__(self, app: ASGIApp, **kwargs) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        skip = scope["type"] != "http" or scope["path"].startswith("/api/media/")
        await (self.app if skip else self.gzip)(scope, receive, send)


app = FastAPI(title="unthread", lifespan=lifespan)

# Vite dev server runs on :5173 and proxies /api, but allow direct CORS too.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)
# Apache compresses the static SPA but NOT what it proxies, so every JSON
# response went out raw. /api/chats is 199KB of it, and TRIAGE_KEYS refetches
# that on every archive and snooze (measured 6.8x here: 199KB -> 29KB). The
# contact map is another 184KB per load. Compressing in the app rather than in
# Apache keeps it next to the payloads it applies to.
#
# SSE needs no exclusion of ours: Starlette skips `text/event-stream`
# (DEFAULT_EXCLUDED_CONTENT_TYPES), which is what /api/events returns. Media does,
# hence the wrapper below.
app.add_middleware(_SelectiveGZip, minimum_size=1000)


@app.middleware("http")
async def log_actions(request: Request, call_next):
    """Record every user-initiated mutation in `action_log`.

    Middleware rather than a call in each endpoint: There are a dozen mutating
    routes and the next one added would silently not be logged. Here it can't
    drift. An endpoint that has something extra worth keeping (a bulk archive's
    count, say) sets `request.state.action_detail` and this picks it up.

    Logging never breaks the request: The row is written after the response is
    produced, and a failed insert is swallowed. Failures are recorded too: A 4xx
    on an archive is exactly the kind of thing you want to see when the UI and the
    DB disagree."""
    if (request.method in ("POST", "PUT", "PATCH", "DELETE")
            and request.url.path.startswith("/api")
            and not request.url.path.startswith(_ACTION_LOG_SKIP)):
        started = time.monotonic()
        response = await call_next(request)
        detail = getattr(request.state, "action_detail", None)
        try:
            async with write_tx(app.state) as db:
                await db.execute(
                    "INSERT INTO action_log (method, path, status, ms, detail) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (request.method, request.url.path, response.status_code,
                     int((time.monotonic() - started) * 1000),
                     json.dumps(detail) if detail is not None else None))
        except Exception:
            logger.exception("action_log insert failed (request still served)")
        return response
    return await call_next(request)


@app.middleware("http")
async def rollback_on_error(request: Request, call_next):
    """Roll the shared connection back when a request dies mid-write.

    Declared AFTER log_actions so it wraps it: This has to see every exception,
    including one raised while the action_log row is being written.

    Every write in the app goes through ONE aiosqlite connection (see lifespan;
    reads borrow from the pool, and cannot write at all). Python's sqlite3
    opens an implicit transaction on the first write and holds it until commit,
    so a handler that raises between its INSERT and its commit leaves that
    transaction OPEN: On the connection every other request uses. Every later
    write then fails, and since those failures also raise without rolling back,
    the connection stays poisoned until the process restarts.

    That is not hypothetical: On 2026-07-31 a reactions insert lost a genuine race
    with the out-of-process pipeline, and the bridge's 5s retry then re-raised on
    the leftover transaction forever. Writes app-wide returned 500 for eight
    minutes, and a service restart only bought ~30 seconds because the next
    aborted write poisoned the new connection the same way. One failed request
    must not outlive itself.

    A write inside db_write.write_tx rolls itself back, so this is the net for one
    that bypassed it. It takes the write lock first: Rolling back while another
    request's write is in flight would discard THAT write instead."""
    try:
        return await call_next(request)
    except Exception:
        try:
            async with app.state.write_lock:
                if app.state.db.in_transaction:
                    await app.state.db.rollback()
        except Exception:
            logger.exception("rollback after a failed request also failed")
        raise


@app.middleware("http")
async def log_slow_requests(request: Request, call_next):
    """Journal any request that took longer than `_SLOW_REQUEST_MS`.

    Declared LAST, so it is the outermost middleware and times everything inside
    it, compression included: What it reports is what the browser waited for,
    minus the network.

    A threshold rather than a line per request, because uvicorn already logs one
    of those and a second would only add noise to read back later. The bytes are
    on the line too: Payload size is the other half of why a response was slow,
    and post-compression it is what actually went over the wire."""
    started = time.monotonic()
    response = await call_next(request)
    ms = int((time.monotonic() - started) * 1000)
    if ms >= _SLOW_REQUEST_MS and not request.url.path.startswith(_SLOW_LOG_SKIP):
        logger.warning("slow %s %s -> %d in %dms (%s bytes)",
                       request.method, request.url.path, response.status_code, ms,
                       response.headers.get("content-length", "?"))
    return response


# Mount /auth (login/logout + Google OAuth). The Google routes only mount when
# the web client is configured. The cookie login/logout routes always mount.
include_auth_routes(app)

# Mount /api/ingest (the bridge's push path). It carries its OWN static
# bearer-token auth (UNTHREAD_INGEST_TOKEN), so it is NOT behind the browser
# Google wall and returns 503 until a token is configured.
from api.ingest import (  # noqa: E402
    SEND_STALE_AFTER_S, WA_SEND_MAX_ATTEMPTS, bridge_status, drop_outbox_file,
    router as ingest_router)
app.include_router(ingest_router)

# The clustering whose labels suggest_interests.py turns into candidate
# interests. There is no Topics page any more, so this is the only reference
# left in the app.
_TOPIC_METHOD = "thread_kmeans"


@app.get("/api/health")
async def health() -> dict:
    """Liveness for uptime checks and `ut deploy`. Open, so it reveals nothing."""
    return {"ok": True}


@app.get("/api/stats", response_model=Stats, dependencies=_AUTH_DEPS)
async def stats(db: aiosqlite.Connection = Depends(reader)) -> Stats:
    async def one(sql: str, params: tuple = ()) -> int:
        async with db.execute(sql, params) as cur:
            return (await cur.fetchone())[0]
    return Stats(
        messages=await one("SELECT COUNT(*) FROM messages"),
        chats=await one("SELECT COUNT(*) FROM chats"),
        thread_embeddings=await one("SELECT COUNT(*) FROM thread_embeddings"),
        # No longer a user-facing surface: The count stays because clustering is
        # now an invisible input (suggest_interests reads these labels), and this
        # route (logged in) or `ut sql` is where ops can see it still runs.
        topics=await one("SELECT COUNT(*) FROM topics WHERE method = ?",
                         (_TOPIC_METHOD,)),
        threads=await one("SELECT COUNT(*) FROM threads"),
        in_scope_chats=await one("SELECT COUNT(*) FROM chats WHERE in_scope = 1"),
    )


@app.get("/api/counts", response_model=Counts, dependencies=_AUTH_DEPS)
async def counts(db: aiosqlite.Connection = Depends(reader)) -> Counts:
    """The view switcher's badge counts. Chats counts what its DEFAULT list
    shows (nothing archived, nothing snoozed) using the same predicates that
    endpoint filters on, so a badge and its list never disagree. Saved and
    Snoozed are simply their totals."""

    async def one(sql: str, params: tuple = ()) -> int:
        async with db.execute(sql, params) as cur:
            return (await cur.fetchone())[0]

    # A chat is still "open" unless it's snoozed or done. A threaded chat is done
    # when all its threads are archived/snoozed (it would drill in empty): That
    # test already subsumes its chat-level snooze, and lets a chat back in as soon
    # as one thread is woken. An un-threaded chat is done when the chat-level
    # marker covers its last incoming message, and hidden while its chat-level
    # snooze is open. Mirrors the client-side filter in web/src/pages/ChatList.tsx.
    live_threads = (f"EXISTS (SELECT 1 FROM threads t "
                    f"WHERE t.chat_id = c.chat_id AND {_listed_sql('t')})")
    await _settle_chat_stats()
    # Joining chat_stats replaces the old `visible > 0` filter: A chat with
    # nothing to render has no row there (chat_stats.PRUNE).
    n_chats = await one(f"""
        {_CS_WITH}
        SELECT COUNT(*) FROM chats c {_CS_JOIN}
        WHERE NOT ({_status_chat_sql()})
          AND (CASE WHEN c.in_scope = 1 THEN {live_threads}
                    ELSE NOT {chat_stats.archived_sql()}
                         AND NOT {chat_stats.snoozed_sql()} END)
    """)
    # Snoozed CARDS, not rows: The Snoozed view shows one card per chat with
    # snoozed threads (expandable) plus one per snoozed un-threaded chat, so the
    # badge counts distinct chats on the thread side.
    n_snoozed = await one(f"""
        {_CS_WITH}
        SELECT (SELECT COUNT(DISTINCT t.chat_id) FROM threads t
                WHERE {_thread_snoozed_sql('t')})
             + (SELECT COUNT(*) FROM chats c {_CS_JOIN}
                WHERE COALESCE(c.in_scope, 0) = 0
                  AND {chat_stats.snoozed_sql()})
    """)
    # Decision 2: Count INTERESTS with anything waiting, not hits. A badge of
    # "1209" for Coffee says nothing you can act on. "3 interests have something"
    # does. Same hidden-filter as the interests list, so badge and list agree.
    #
    # "Waiting" means holding an unarchived hit: The same thing it means for
    # Chats. This badge briefly counted UNSEEN hits instead, against a watermark
    # that opening the page moved. That was the app's only claim to track what
    # you had looked at, and archiving is how everything else here is dealt with.
    n_interests = await one(f"""
        SELECT COUNT(*) FROM interests i
        WHERE i.subscribed = 1 AND i.dismissed_at IS NULL
          AND EXISTS (SELECT 1 FROM interest_hits h
                      JOIN messages m ON m.msg_id = h.msg_id
                      WHERE h.interest_id = i.interest_id
                        AND h.version = i.version AND h.verdict = 1
                        AND NOT {triage_sql.MSG_HIDDEN})
    """)
    # Muted threads that still resolve to a live thread row, matching /api/muted
    # (a mute whose key no longer exists is dormant, not listed, so not counted).
    n_muted = await one(f"""
        SELECT COUNT(*) FROM thread_mutes tm
        JOIN threads t ON t.stable_key = tm.stable_key
        WHERE {_THREAD_VISIBLE} > 0
    """)
    return Counts(
        chats=n_chats,
        interests=n_interests,
        saved=await one("SELECT COUNT(*) FROM saved_messages"),
        snoozed=n_snoozed,
        muted=n_muted,
    )


# ------------------------------------------------------------- notifications --
# What is worth a browser notification: Anything in a chat I have not muted in
# WhatsApp itself.
#
# This used to be an engagement heuristic (un-threaded chat / replied-in thread /
# saved thread). Measured over 28 days it passed 1724 of 2610 incoming messages
# against mute's 1551, so it was not even the quieter rule, and the two disagreed
# in both directions. Its worst leak was a chat like a news feed: `in_scope = 0`
# means "the chat is the unit", which passed 100% of a group I had muted on the
# phone months earlier.
#
# Mute wins because it is a STATEMENT, not a guess. It is also the rule the reader
# already knows, since it is WhatsApp's own, which is the whole reason for
# choosing it over the slightly quieter mute-AND-engagement combination.

# Never hand back more than this in one poll. A phone backup can land months of
# history at once, and a notification per row would be a denial of service on the
# reader. The client says "and N more" from the shortfall.
_NOTIFY_MAX = 20


def _notify_worthy() -> str:
    """SQL boolean over alias `m`: Is this message's chat unmuted in WhatsApp?

    `chats.wa_muted_until` is unix seconds as whatsmeow stores it: 0 = not muted,
    -1 = muted forever, otherwise the second the mute expires. A timed mute
    therefore lapses on its own, with nothing to run and nothing to clean up.

    Self-contained (its own EXISTS rather than a join the caller supplies), so it
    can be dropped into any query holding an `m`, the way the triage fragments are.

    A chat the bridge has never reported settings for reads 0, which notifies.
    That is the right default: Silence has to be asked for."""
    return """NOT EXISTS (
        SELECT 1 FROM chats c_mu
        WHERE c_mu.chat_id = m.chat_id
          AND (c_mu.wa_muted_until = -1
               OR c_mu.wa_muted_until > strftime('%s','now'))
    )"""


async def _notify_rows(db, since: int, limit: int = _NOTIFY_MAX,
                       newest_first: bool = False) -> list:
    """Everything newer than `since` (epoch seconds) that the reader asked to be
    interrupted for.

    Two kinds: An incoming message, and someone reacting to one of MINE (a
    reaction on someone else's message is a conversation between other people).
    Both obey `_notify_worthy`, and both skip anything already dealt with: Done,
    snoozed or muted, so clearing a chat also stops it ringing.

    `since` is a wall clock, not a cursor the server keeps, which is what makes a
    phone backup landing a year of history harmless: Those rows carry their own
    old timestamps and simply fall outside the window.

    `limit` and `newest_first` are for the cleanup pass (`_clear_set`), which asks
    the same question over a much wider window and wants the NEWEST of it. A poll
    wants the oldest, so it can show them in the order they arrived."""
    msgs_sql = f"""
        SELECT 'message' AS kind, m.msg_id, m.chat_id, {_chat_name_sql()} AS chat_name,
               m.thread_id,
               -- Named only in a group: in a 1:1 the chat title already IS the
               -- sender, and repeating it reads as a stutter in the notification.
               CASE WHEN c.chat_type = 'group' THEN {_sender_name_sql()} END AS sender,
               {_BODY} AS body, NULL AS emoji, CAST(m.ts AS INTEGER) AS ts,
               m.media_kind, m.media_duration
        FROM messages m
        JOIN chats c ON c.chat_id = m.chat_id
        {_sender_joins()}
        WHERE m.ts > ? AND m.from_me = 0 AND {_VISIBLE_MSG}
          AND NOT {_MSG_HIDDEN} AND NOT {_msg_thread_muted()}
          AND NOT ({_status_chat_sql('m.chat_id')})
          AND {_notify_worthy()}
    """
    # A reaction has no visibility of its own: It inherits the message it lands
    # on, which is why this repeats the same guards against `m` rather than
    # filtering reactions directly.
    reacts_sql = f"""
        SELECT 'reaction' AS kind, m.msg_id, m.chat_id, {_chat_name_sql()} AS chat_name,
               m.thread_id,
               -- Who reacted, on the same rule the message half uses: Named only
               -- in a group (app feedback #7). NULL where nobody is named, which
               -- is every reaction from a phone backup, and the notification then
               -- reads exactly as it did before.
               CASE WHEN c.chat_type = 'group'
                    THEN NULLIF(rc.name, '') END AS sender,
               {_BODY} AS body, rx.emoji AS emoji, CAST(rx.ts AS INTEGER) AS ts,
               m.media_kind, m.media_duration
        FROM reactions rx
        JOIN messages m ON m.msg_id = rx.msg_id
        JOIN chats c ON c.chat_id = m.chat_id
        LEFT JOIN contacts rc ON rc.jid_key = {_bare_jid_sql('rx.actor')}
        WHERE rx.ts > ? AND rx.from_me = 0 AND m.from_me = 1
          AND NOT {_MSG_HIDDEN} AND NOT {_msg_thread_muted()}
          AND {_notify_worthy()}
    """
    async with db.execute(
        f"SELECT * FROM ({msgs_sql} UNION ALL {reacts_sql}) "
        f"ORDER BY ts {'DESC' if newest_first else 'ASC'} LIMIT ?",
        (since, since, limit)) as cur:
        return await cur.fetchall()


@app.get("/api/notifications", response_model=NotifyPage, dependencies=_AUTH_DEPS)
async def notifications(
    since: int = Query(..., description="epoch seconds; only newer than this"),
    db: aiosqlite.Connection = Depends(reader),
) -> NotifyPage:
    """The poll a LIVE page runs to draw its own notifications (useNotify.ts).
    The same rows reach a browser that isn't running at all over Web Push, which
    is `push_new` below: One rule, two roads.

    The client re-arms `since` from `now` in the response rather than from its own
    clock, so a skewed browser can't skip or repeat a window."""
    now = int(time.time())
    rows = await _notify_rows(db, since)
    return NotifyPage(items=[NotifyItem(**dict(r)) for r in rows], now=now)


# ------------------------------------------------------------------ web push --
# The same notifications, for a browser that is not running. The path above needs
# a live tab to do the drawing, and iOS suspends a home-screen web app the moment
# it leaves the foreground, so on a phone that path can never fire. Here the
# server sends, and the service worker wakes up to draw it (web/public/sw.js).
# push.py holds the VAPID key and moves the bytes.


@app.get("/api/push/key", dependencies=_AUTH_DEPS)
async def push_key() -> dict:
    """The public key a browser subscribes with. Null where this deployment has
    none, which the client reads as "in-page notifications only"."""
    return {"key": push.public_key()}


@app.post("/api/push/subscribe", dependencies=_AUTH_DEPS)
async def push_subscribe(body: PushSubscriptionIn, request: Request) -> dict:
    """Remember a browser, so it can be pushed to.

    Idempotent: The app re-sends its subscription on every load, and the endpoint
    alone identifies the browser. A NEW row's watermark starts at now, so signing
    up says "tell me what arrives from here on" rather than replaying a backlog
    the device was never going to be told about."""
    if not body.keys.get("p256dh") or not body.keys.get("auth"):
        raise HTTPException(400, "subscription is missing its keys")
    async with write_tx(app.state) as db:
        await db.execute(
            "INSERT INTO push_subscriptions "
            "(endpoint, p256dh, auth, ua, last_ts, origin) VALUES (?,?,?,?,?,?) "
            # last_ts is deliberately NOT in the update: This is the same browser
            # saying hello again, and rewinding its watermark would replay a window.
            "ON CONFLICT(endpoint) DO UPDATE SET "
            "p256dh = excluded.p256dh, auth = excluded.auth, ua = excluded.ua, "
            "origin = excluded.origin",
            (body.endpoint, body.keys["p256dh"], body.keys["auth"], body.ua,
             int(time.time()), request.headers.get("origin")))
    return {"subscribed": True}


@app.post("/api/push/unsubscribe", dependencies=_AUTH_DEPS)
async def push_unsubscribe(body: PushEndpointIn) -> dict:
    """Forget a browser: Notifications switched off, or the browser dropped its
    subscription and minted a new one."""
    async with write_tx(app.state) as db:
        await db.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ?", (body.endpoint,))
    return {"subscribed": False}


# WhatsApp @-mentions sit in the stored text as the mentioned user's bare id
# (`@<digits>`: A phone number or a LID, the same identifier as messages.sender).
# The app resolves those in the browser (web/src/lib/contacts.tsx), but a push
# payload is written HERE, so this is the one place the server still has to. 5+
# digits, so it can't match "@1" or a handle.
_MENTION_RE = re.compile(r"@(\d{5,})")


async def _mention_names(db, bodies) -> dict[str, str]:
    """Map the bare mention ids found in `bodies` to contact names. One query for
    the whole batch, because a push fan-out formats every row at once."""
    ids: set[str] = set()
    for b in bodies:
        if b:
            ids.update(_MENTION_RE.findall(b))
    if not ids:
        return {}
    async with db.execute(
        f"SELECT jid_key, name FROM contacts WHERE jid_key IN ({','.join('?' * len(ids))})",
        tuple(ids)) as cur:
        return {k: n async for k, n in cur if n}


def _apply_mentions(body: str | None, names: dict[str, str]) -> str | None:
    """Rewrite `@<id>` to `@<name>` where a name is known. Leave the rest."""
    if not body or not names:
        return body
    return _MENTION_RE.sub(lambda m: "@" + names.get(m.group(1), m.group(1)), body)


# Show at most this many pushes FROM ONE CHAT as themselves. Past that the chat
# collapses to a line of its own. Same number as the in-page path (useNotify.ts
# MAX_INDIVIDUAL): Four notifications stacked is already a wall, and the point of
# the summary is that you go and look rather than read them in the corner of the
# screen.
_PUSH_MAX_INDIVIDUAL = 3

# And at most this many chats before even those collapse into one global line.
# The per-chat summary is bounded by conversations rather than messages, which is
# already far tighter, but a quiet hour followed by a burst can still reach
# _NOTIFY_MAX of them.
_PUSH_MAX_CHATS = 3

# Wait this long after an ingest before sending, so a burst of arrivals becomes
# one fan-out instead of one per message.
_PUSH_COALESCE_S = 3.0

# True while a fan-out is scheduled or running. One at a time: Further bumps land
# inside the window above and are already covered by the run that is waiting.
_push_pending = False


# What an attachment is called in a notification, keyed by media_kind. Emoji
# because the body is one short line with no room for a label, and WhatsApp's own
# notifications read the same way. Must stay in step with useNotify.ts MEDIA_NOUN.
_MEDIA_NOUN = {
    "audio": "🎤 Voice message", "contact": "👤 Contact card",
    "document": "📎 Document", "image": "📷 Photo",
    "sticker": "🖼️ Sticker", "video": "🎥 Video",
}


def _media_body(row, body: str) -> str:
    """The notification body for a media message: Its caption behind the kind's
    emoji, or the kind's own name when there is no caption. Media with neither
    used to render an empty notification, which is the whole of app feedback #2.

    The length rides along for audio and video when the bridge captured one
    (messages.media_duration, live path only). No length is simply left off."""
    kind = row["media_kind"]
    noun = _MEDIA_NOUN.get(kind or "")
    if not noun:
        return body
    if body:
        return f"{noun.split(' ', 1)[0]} {body}"
    secs = row["media_duration"]
    return f"{noun} ({secs // 60}:{secs % 60:02d})" if secs else noun


def _push_lines(row, names: dict[str, str]) -> tuple[str, str]:
    """Title and body for one row, matching what the in-page path builds
    (useNotify.ts `lines`): The same notification arriving by a different road.

    The person leads, the chat follows, the message or reaction comes last (app
    feedback #7). `sender` carries the person and is set only in a group, for a
    reaction as much as for a message: In a 1:1 the chat title already IS them,
    and repeating it reads as a stutter. The `@` separator is WhatsApp's own."""
    chat = row["chat_name"] or row["chat_id"]
    title = f"{row['sender']} @ {chat}" if row["sender"] else chat
    body = _media_body(row, _apply_mentions(row["body"], names) or "")
    if row["kind"] == "reaction":
        return title, f"{row['emoji'] or '👍'} on “{body or 'your message'}”"
    return title, body


def _push_href(row) -> str:
    """Where the notification lands, matching web/src/lib/deepLink.ts: A threaded
    message is addressed in its THREAD, because in the chat feed the thread's card
    stands in front of it."""
    if row["thread_id"] is not None:
        return f"/threads/{row['thread_id']}?m={row['msg_id']}"
    return f"/chats/{quote(row['chat_id'], safe='')}?m={row['msg_id']}"


def _push_items(rows, names: dict[str, str]) -> list[dict]:
    """The notifications a device should be showing for `rows`, grouped per chat.

    One rule, two roads again: web/src/lib/useNotify.ts `plan` builds the same
    list in the browser, and the two must agree on the tags or the same message
    takes two slots on a screen both of them reach.

    Grouping per chat is what keeps a collapsed notification useful. A summary
    that spans chats can only ever point at /chats, and carries no chat_id, so
    nothing can later decide whether it has been dealt with. A per-chat one deep
    links into its own newest message and IS matchable, which is what the cleanup
    below needs.

    `data` rides along on every one of them: `kind` says which of the three
    shapes it is, and `ts` bounds the cleanup to notifications it can reason
    about (see _clear_set)."""
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(r["chat_id"], []).append(r)
    if len(groups) > _PUSH_MAX_CHATS:
        chats = [g[0]["chat_name"] or g[0]["chat_id"] for g in groups.values()]
        return [{"title": f"{len(rows)} new messages", "body": ", ".join(chats[:3]),
                 "tag": "ut-many", "url": "/chats",
                 "data": {"kind": "many", "ts": max(r["ts"] for r in rows)}}]
    items: list[dict] = []
    for chat_id, group in groups.items():
        if len(group) > _PUSH_MAX_INDIVIDUAL:
            newest = max(group, key=lambda r: r["ts"])
            items.append(
                {"title": newest["chat_name"] or chat_id,
                 "body": f"{len(group)} new messages",
                 "tag": f"ut-chat-{chat_id}", "url": _push_href(newest),
                 "data": {"kind": "chat", "chat_id": chat_id,
                          "msg_id": newest["msg_id"], "ts": newest["ts"]}})
            continue
        for r in group:
            title, body = _push_lines(r, names)
            # Tagged per message exactly as the in-page path tags it, so when both
            # roads reach the same open browser the second REPLACES the first on
            # screen instead of stacking a second copy of it.
            items.append(
                {"title": title, "body": body, "tag": f"ut-{r['msg_id']}",
                 "url": _push_href(r),
                 "data": {"kind": "one", "chat_id": chat_id,
                          "msg_id": r["msg_id"], "ts": r["ts"]}})
    return items


# ------------------------------------------------------ push diagnostics --
# Both halves of one notification decision, in one table (db/schema.sql push_log,
# read with `ut push-log`). The server half is here, the device half arrives at
# /api/push/debug from web/public/sw.js.
#
# Only sends are recorded. A fan-out that found nothing new drew nothing on any
# device, so it cannot explain a notification, and the ingest path calls push_new
# every few seconds while the bridge is busy: Logging those would bury the rows
# that matter. The pairing is the point. A worker row with no server row before
# it is the device announcing something nobody sent.


def _device(endpoint: str) -> str:
    """A push endpoint's last 12 characters: Enough to tell the phone from the
    laptop across log rows, without writing down a URL that can push to them."""
    return endpoint[-12:]


async def _push_log(db, side: str, kind: str, device: str | None,
                    detail: dict) -> None:
    """Record one notification decision. Never raises: This is diagnostics, and a
    notification must not be lost because its log line was. The caller commits."""
    try:
        await db.execute(
            "INSERT INTO push_log (side, kind, device, detail) VALUES (?,?,?,?)",
            (side, kind, device, json.dumps(detail, ensure_ascii=False)))
    except Exception:
        logger.exception("push_log write failed (ignored)")


class PushDebugIn(BaseModel):
    kind: str
    endpoint: Optional[str] = None
    detail: dict = {}


@app.post("/api/push/debug", dependencies=_AUTH_DEPS)
async def push_debug(body: PushDebugIn) -> dict:
    """What the service worker did with a push: What it was holding, what it
    closed, what it drew, and why (web/public/sw.js `report`).

    This is the half that was missing. Every rule about redrawing, replacing or
    suppressing a notification runs on the device, so a complaint about one had
    no evidence behind it at all: The server can only prove what it sent.

    Write-only, best-effort, and it accepts whatever shape the worker sends: An
    older worker still reporting after a deploy is worth more than a 422."""
    async with write_tx(app.state) as db:
        await _push_log(db, "worker", body.kind[:32],
                        _device(body.endpoint) if body.endpoint else None,
                        body.detail)
    return {"logged": True}


async def push_new() -> None:
    """Push what has arrived to every subscribed browser, each on its own watermark.

    Called from the ingest path (api/ingest.py) beside the SSE bump: The same
    event, for the browsers a bump can't reach because nothing is running there.

    Best-effort throughout, and a device's watermark moves whether or not its send
    worked. A push service having a bad minute costs one interruption. Holding the
    watermark back instead would make that device replay the same rows on every
    ingest from then on."""
    global _push_pending
    if _push_pending or push.public_key() is None:
        return
    _push_pending = True
    try:
        await asyncio.sleep(_PUSH_COALESCE_S)
        db = app.state.db
        async with db.execute(
            "SELECT endpoint, p256dh, auth, last_ts FROM push_subscriptions") as cur:
            subs = await cur.fetchall()
        if not subs:
            return
        dead: list[str] = []
        delivered: list[str] = []
        logged: list[tuple[str, dict]] = []
        now = int(time.time())
        # Every send carries the cleanup set too: An arrival is a free chance to
        # drop what the reader has since dealt with somewhere else.
        _, clear = await _clear_set(db)
        for s in subs:
            rows = await _notify_rows(db, s["last_ts"])
            if not rows:
                continue
            names = await _mention_names(db, [r["body"] for r in rows])
            items = _push_items(rows, names)
            sent = await push.send(
                {"endpoint": s["endpoint"],
                 "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                {"items": items, "clear": clear})
            logged.append((_device(s["endpoint"]),
                {"result": sent, "since": s["last_ts"], "n_rows": len(rows),
                 "items": [it["tag"] for it in items],
                 "oldest": min(r["ts"] for r in rows),
                 "clear_since": clear["since"], "n_clear": len(clear["msg_ids"])}))
            (dead if sent == "gone" else delivered).append(s["endpoint"])
        # Written after the sends, not between them: Each send is a network call,
        # and every other write waits while this one holds the lock.
        async with write_tx(app.state) as db:
            for device, detail in logged:
                await _push_log(db, "server", "new", device, detail)
            await db.executemany(
                "UPDATE push_subscriptions SET last_ts = ? WHERE endpoint = ?",
                [(now, endpoint) for endpoint in delivered])
            await db.executemany(
                "DELETE FROM push_subscriptions WHERE endpoint = ?",
                [(endpoint,) for endpoint in dead])
    except Exception:
        logger.exception("push fan-out failed (ignored)")
    finally:
        _push_pending = False


# ------------------------------------------------- clearing notifications --
# A notification belongs to the device that drew it: There is no cross-device
# API, so every device has to be told, and each closes its own. What follows is
# the telling. The closing itself is web/public/sw.js `clearStale`.
#
# The rule is `_notify_rows`, unchanged. Deciding "has this been dealt with?" any
# other way is the trap triage_sql.py exists to close: A notification cleared on
# a rule the feed disagrees with vanishes for something still sitting in the list.

# How far back a cleanup looks. Beyond it a notification is LEFT ALONE: The
# recompute cannot tell "dealt with" from "before my window", and closing
# something on that guess is the one failure worth avoiding. It was 12h until
# 2026-10-06, which left most of what one Chrome held (15 of 19) unclearable.
_CLEAR_WINDOW_S = 3 * 86400

# The window of a cleanup-only push. The worker may redraw anything inside
# `since` there, or draw its fallback, and on a non-Chromium device that is a
# fresh banner. 12h keeps the oldest thing it can ring for as young as before.
_REDRAW_WINDOW_S = 12 * 3600

# Room to spare over the window: The unmuted feed runs ~55 messages a DAY. It
# exists so a pathological backfill can't make the set unbounded.
_CLEAR_MAX = 200


async def _clear_set(db, window_s: int = _CLEAR_WINDOW_S) -> tuple[list, dict]:
    """What every device should still be showing, and the rows behind it.

    The dict is what travels: `since` bounds which notifications may be judged,
    and the two id lists answer the three notification shapes `_push_items`
    draws. A per-message one survives while its msg_id is listed, a per-chat one
    while its chat has anything left, and the global one while anything at all
    does."""
    since = int(time.time()) - window_s
    rows = await _notify_rows(db, since, limit=_CLEAR_MAX, newest_first=True)
    # A cut list must not claim the time it no longer covers: An open row past
    # the cut would read as dealt with and close.
    if len(rows) == _CLEAR_MAX:
        since = rows[-1]["ts"] + 1
    return rows, {"since": since,
                  "msg_ids": [r["msg_id"] for r in rows],
                  "chat_ids": list(dict.fromkeys(r["chat_id"] for r in rows))}


@app.get("/api/notifications/clear", dependencies=_AUTH_DEPS)
async def notifications_clear(db: aiosqlite.Connection = Depends(reader)) -> dict:
    """The cleanup set for a LIVE page, which hands it straight to its service
    worker. The same thing reaches a browser that isn't running inside a push."""
    _, clear = await _clear_set(db)
    return clear


# True while a triage fan-out is scheduled or running. See _push_pending.
_triage_pending = False


async def push_triage() -> None:
    """A triage gesture landed: Tell the phones to drop what it dealt with.

    Nothing arrived, so no watermark moves and nothing new is drawn. The payload
    is the cleanup set plus ONE fallback item, and the worker prefers re-showing a
    notification the device already has: iOS enforces `userVisibleOnly`, and a
    same-tag re-show satisfies it by replacing in place, which does not alert.

    An empty cleanup set means nothing is open, so there is nothing legal to show
    and nothing is sent at all. Those notifications clear on the live-page path
    the next time the app is opened (decided 2026-08-27:
    docs/notification-clearing.md).

    The device that did the archiving needs no special case. It has a focused
    window, and the worker draws nothing while one is focused. Chromium devices
    ignore the fallback too: Their push rule needs no redraw (sw.js QUIET_OK)."""
    global _triage_pending
    if _triage_pending or push.public_key() is None:
        return
    _triage_pending = True
    try:
        await asyncio.sleep(_PUSH_COALESCE_S)
        db = app.state.db
        rows, clear = await _clear_set(db, _REDRAW_WINDOW_S)
        if not rows:
            return
        async with db.execute(
            "SELECT endpoint, p256dh, auth FROM push_subscriptions") as cur:
            subs = await cur.fetchall()
        names = await _mention_names(db, [rows[0]["body"]])
        payload = {"clear": clear, "fallback": _push_items(rows[:1], names)[0]}
        dead: list[str] = []
        logged: list[tuple[str, dict]] = []
        for s in subs:
            sent = await push.send(
                {"endpoint": s["endpoint"],
                 "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}}, payload)
            logged.append((_device(s["endpoint"]),
                {"result": sent, "fallback": payload["fallback"]["tag"],
                 "clear_since": clear["since"],
                 "n_clear": len(clear["msg_ids"])}))
            if sent == "gone":
                dead.append(s["endpoint"])
        # After the sends, as in push_new.
        async with write_tx(app.state) as db:
            for device, detail in logged:
                await _push_log(db, "server", "triage", device, detail)
            await db.executemany(
                "DELETE FROM push_subscriptions WHERE endpoint = ?",
                [(endpoint,) for endpoint in dead])
    except Exception:
        logger.exception("triage push fan-out failed (ignored)")
    finally:
        _triage_pending = False


# ------------------------------------------------- reading media on arrival --
# A voice message is only useful when you can read it, and the reader is looking
# at the chat NOW. So the transcript is bought the moment the audio lands rather
# than on the next batch run: api/ingest.py calls read_new_media() from the
# media-cache path, the one point where both the message row and its bytes exist.
#
# The phone backfill writes messages.media_path directly and never passes through
# there, so the archive's own history still belongs to `ut transcribe`.
#
# An image is described on the same trigger (describe_images.py).

# A voice note usually arrives with friends, so wait a moment and buy the whole
# burst in one pass instead of a thread per message.
_MEDIA_COALESCE_S = 5
# Most one pass will buy. A pass re-checks when it is done, so a real burst still
# finishes. The cap is here so an unexpected backlog (a re-ingest, a bug) cannot
# spend the whole archive's worth of calls with nobody watching.
_MEDIA_LIVE_MAX = 20
_MEDIA_LIVE_PASSES = 3

# True while a live pass is scheduled or running. See _push_pending.
_reading_media = False


def _read_media_sync() -> int:
    """Transcribe and describe what is pending, newest first. For a worker thread.

    Returns the number of new transcripts.

    Its own sqlite3 connection, not the app's aiosqlite one: This runs off the
    event loop, and transcribe_voice.py is synchronous throughout. Imported here
    rather than at module scope so the server does not carry the Gemini client
    machinery (or transcribe_voice's logging setup) just to boot."""
    import describe_images
    import transcribe_voice

    conn = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_S)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_S * 1000}")
        conn.execute("PRAGMA foreign_keys = ON")
        total = 0
        # Re-check after each pass: A voice note can land WHILE this one runs, and
        # the in-flight guard drops its trigger. A pass that stored nothing ends
        # the loop, so a message whose bytes we don't hold cannot spin here.
        for _ in range(_MEDIA_LIVE_PASSES):
            ids = transcribe_voice.candidates(conn, _MEDIA_LIVE_MAX,
                                              retranscribe=False, retry_failed=False)
            done, failed = transcribe_voice.run(conn, ids) if ids else (0, 0)
            total += done
            images = describe_images.candidates(conn, _MEDIA_LIVE_MAX)
            stored = done + failed + (sum(describe_images.run(conn, images)) if images else 0)
            if not stored:
                break
        return total
    finally:
        conn.close()


async def read_new_media() -> None:
    """Buy transcripts and descriptions for the media that just arrived.

    Called from the ingest path (api/ingest.py) when cached media turns out to be
    audio or an image. Best-effort and never raises into an otherwise-good
    ingest: A failed Gemini call costs one message its text until the next run,
    not the bytes we just stored.

    Drops its trigger while a pass is in flight, exactly like push_new. Safe
    because the running pass re-checks before it ends, so the note that arrived
    mid-pass is still bought."""
    global _reading_media
    if _reading_media:
        return
    _reading_media = True
    try:
        await asyncio.sleep(_MEDIA_COALESCE_S)
        spent_before = genai_usage.snapshot()
        n = await asyncio.to_thread(_read_media_sync)
        genai_usage.log_report("read media (live)", since=spent_before)
        if n:
            # Wake the open page. The transcript lands in the DB long after the
            # response that triggered this went out, and nothing else would ask
            # again: Without this the reader stares at a player with no text.
            app.state.events.publish({"type": "changed"})
    except Exception:
        logger.exception("live transcribe failed (ignored)")
    finally:
        _reading_media = False


# Seconds between SSE keepalive comments: Under the ~30-60s idle-timeout most
# proxies impose, so an otherwise-quiet stream stays open.
_SSE_KEEPALIVE_S = 20


@app.get("/api/events", dependencies=_AUTH_DEPS)
async def events(request: Request) -> StreamingResponse:
    """Live push: A 'changed' bump whenever new content lands (message/reaction
    ingest), so the SPA refetches live instead of polling. Cookie auth (EventSource
    can't set headers) rides the same session as every other /api call. On connect
    we emit a 'ready' event. The client does one reconcile-refetch then: That plus
    EventSource's own auto-reconnect makes any bump missed while disconnected
    self-heal, with no backup poll."""
    hub: EventHub = app.state.events
    q = hub.subscribe()

    async def stream():
        try:
            yield "event: ready\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE_S)
                    yield f"data: {json.dumps(ev)}\n\n"
                except asyncio.TimeoutError:
                    # A named 'ping' (not a bare ': comment') so the client can SEE
                    # it: EventSource hides comment lines from JS, but the client's
                    # liveness watchdog needs observable traffic to tell a live-but-
                    # idle stream from one that died silently. See useLiveEvents.ts.
                    yield "event: ping\ndata: {}\n\n"
        finally:
            hub.unsubscribe(q)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # defeat proxy response buffering
        },
    )




# ------------------------------------------------------------------- threads --
# See docs/threading-design.md. Phase A gives large group chats deterministic
# day-window threads. These endpoints let the app drill chats → threads →
# messages.


# ----------------------------------------------------------------- interests --
#
# An interest is a saved query, not a partition. Recall is broad and free (FTS
# over LLM-expanded terms), an LLM judge keeps what actually matches, and the
# verdicts land in interest_hits. interests.py owns the write side. This is the
# read side plus CRUD. See a private design note.

_HIT_CONTEXT = 2      # messages shown either side of a run of matches
_HIT_GAP_SEC = 900    # matches closer than this in one chat are one conversation
_DUP_CHARS = 80       # shortest body worth collapsing across chats as a cross-post

# Interests whose capped pass is in flight right now. In-process state, which is
# correct because there is exactly one server process (uvicorn, no --workers) and
# wrong the moment that changes: A second worker would not see this set and
# would happily start a second paid pass over the same interest.
_judging: set[int] = set()


def _pass_sync(interest_id: int, limit: int) -> tuple[int, int]:
    """Judge an interest's `limit` newest candidates NOW. For a worker thread.

    Its own sqlite3 connection, not the app's aiosqlite one: This runs off the
    event loop, and interests.py is synchronous throughout.

    Does not check `subscribed`: A suggestion preview spends on an interest the
    reader has not taken up, deliberately. Every caller decides that first."""
    import interests as interests_mod

    conn = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_S)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_S * 1000}")
        conn.execute("PRAGMA foreign_keys = ON")
        row = conn.execute(
            "SELECT * FROM interests WHERE interest_id = ?", (interest_id,)).fetchone()
        if row is None:
            return 0, 0
        client = interests_mod._client()
        if client is None:
            return 0, 0
        return interests_mod.run_interest(
            conn, client, row,
            RunBudget(INTEREST_BUDGET_SEC, INTEREST_CIRCUIT_TRIP),
            RateLimiter(rpm=LABEL_RPM), limit=limit)
    finally:
        conn.close()


async def _kick_pass(interest_id: int, limit: int = INTEREST_FIRST_PASS) -> None:
    """Start a capped pass in the background, at most one per interest.

    Deliberately NOT awaited in the request: Expansion plus five judge calls runs
    tens of seconds, which would hold the HTTP request open past the reverse
    proxy's patience and freeze the dialog the reader is looking at. The client
    polls `judging` instead, and hits appear as they land."""
    if interest_id in _judging:
        return
    _judging.add(interest_id)

    async def _run():
        # What this pass alone spent. The tally is process-global and the server
        # is long-lived, so reporting it whole would report every pass since boot.
        spent_before = genai_usage.snapshot()
        try:
            accepted, judged = await asyncio.to_thread(_pass_sync, interest_id, limit)
            logger.info("interest %d pass (cap %d): judged %d, accepted %d",
                        interest_id, limit, judged, accepted)
            genai_usage.log_report(f"interest {interest_id}", since=spent_before)
        except Exception:
            logger.exception("interest %d pass failed", interest_id)
        finally:
            _judging.discard(interest_id)
            # Wake the open detail page even when the pass found nothing, so the
            # spinner resolves to an honest empty state instead of hanging.
            app.state.events.publish({"type": "interest", "interest_id": interest_id})

    asyncio.create_task(_run())


def _hit_hidden(archived: bool) -> str:
    """Triage filter for a hit's message. Interests own no dismissal of their own
    (decision 1): A hit you archived is hidden here exactly as it is everywhere."""
    return "" if archived else f" AND NOT {triage_sql.MSG_HIDDEN}"


async def _interest_or_404(db, interest_id: int):
    async with db.execute(
        "SELECT * FROM interests WHERE interest_id = ?", (interest_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, "interest not found")
    return row


async def _maybe_preview(db, i) -> bool:
    """Judge a capped sample of a suggestion the reader just opened, ONCE per
    version. Returns whether this interest is a suggestion (so the page can say
    what it is looking at).

    Without this a suggestion opens empty, which says nothing about whether the
    subject is worth tracking: The one question the tier exists to answer. Once
    per version because `unjudged` would otherwise hand the judge the NEXT 50
    candidates on every reopen: A suggestion you keep glancing at would quietly
    cost more than one you track.

    Expanded terms are the marker, not verdicts: A pass that retrieved nothing
    writes no verdict rows, so keying on those would re-kick it on every open and
    leave the page polling `judging` forever over a subject the corpus has no
    messages for. Terms are the first thing a pass writes and are cached per
    version, so they mean exactly "this ran": With one exception, an expansion
    that failed, which also writes no terms and is therefore recorded on the
    interest itself. Without that a broken suggestion would bill a fresh pass
    every time the page was opened."""
    if i["subscribed"] or i["source"] != "auto" or i["dismissed_at"] is not None:
        return False
    if i["expand_failed_version"] == i["version"]:
        return True
    async with db.execute(
        "SELECT 1 FROM interest_terms WHERE interest_id = ? AND version = ? LIMIT 1",
        (i["interest_id"], i["version"])) as cur:
        ran = await cur.fetchone()
    if not ran:
        await _kick_pass(i["interest_id"], INTEREST_PREVIEW)
    return True


async def _hit_window(db, chat_id: str, from_ts: int, to_ts: int, media_cutoff: int):
    """The matched run plus `_HIT_CONTEXT` messages either side, chronological.

    Two round-trips per card: One to find the bounds, one to read the rows. The
    obvious single-query form (ROW_NUMBER over the chat, filter on rank) would
    rank every message in a 20k-message group to pick four neighbours."""
    async with db.execute(
        """SELECT
             (SELECT ts FROM messages WHERE chat_id = ?1 AND ts < ?2
                AND is_visible = 1 ORDER BY ts DESC LIMIT 1 OFFSET ?4),
             (SELECT ts FROM messages WHERE chat_id = ?1 AND ts > ?3
                AND is_visible = 1 ORDER BY ts ASC LIMIT 1 OFFSET ?4)""",
            (chat_id, from_ts, to_ts, _HIT_CONTEXT - 1)) as cur:
        lo, hi = await cur.fetchone()
    # A NULL bound means the chat has FEWER than _HIT_CONTEXT messages on that
    # side, so the window runs to the end of the chat, not back to the match
    # itself. Falling back to the run's own bound would drop the one or two
    # neighbours that do exist, which is precisely the case where context is
    # scarcest and matters most.
    sql = _MSG_SELECT.format(where="m.chat_id = ? AND m.ts BETWEEN ? AND ?")
    async with db.execute(
        sql + " ORDER BY m.ts, m.msg_id",
        (chat_id, lo if lo is not None else 0,
         hi if hi is not None else 2 ** 62)) as cur:
        return [_message_out(r, media_cutoff) for r in await cur.fetchall()]


async def _run_messages(db, chat_id: str, run: list, media_cutoff: int):
    """What one card shows: Each burst of matches with its neighbours, merged.

    A card can now span a whole thread, and the span is NOT the window: The
    matches in a thread may sit hours apart, and everything the chat said in
    between is not context, it is a different conversation. Reading the outer
    bounds would have put 657 messages on the worst card here. So the window is
    still built per burst of matches (`_HIT_GAP_SEC`), and the bursts are then
    concatenated: A two-burst card shows ~10 messages, not six hours of group
    chat. Each message carries its own timestamp, so the jump between bursts
    reads as the gap it is."""
    bursts: list[list] = []
    for h in run:   # newest-first, like `run`
        if bursts and bursts[-1][-1]["ts"] - h["ts"] <= _HIT_GAP_SEC:
            bursts[-1].append(h)
        else:
            bursts.append([h])
    out: dict[int, object] = {}
    for burst in bursts:
        for m in await _hit_window(
                db, chat_id, burst[-1]["ts"], burst[0]["ts"], media_cutoff):
            out.setdefault(m.msg_id, m)   # bursts can share a neighbour
    return sorted(out.values(), key=lambda m: (m.ts, m.msg_id))


# COUNT over `m`, not `h`: The triage filter lives on the messages join, so
# counting hits would count the ones it just excluded.
_CARDS_SQL = """
    SELECT i.interest_id, i.label, i.description, i.subscribed,
           i.expand_failed_version = i.version AS expand_failed,
           COUNT(m.msg_id) AS n_hits,
           CAST(MAX(m.ts) AS INTEGER) AS last_ts
    FROM interests i
    LEFT JOIN interest_hits h ON h.interest_id = i.interest_id
         AND h.version = i.version AND h.verdict = 1
    LEFT JOIN messages m ON m.msg_id = h.msg_id{hidden}
    WHERE {where}
    GROUP BY i.interest_id
    ORDER BY {order}"""

# A suggestion is an auto-sourced interest the reader has neither taken up nor
# turned down. Both of those are terminal: Subscribed makes it theirs, and
# dismissed_at is a tombstone suggest_interests.py must keep seeing, or the next
# clustering offers the same subject straight back.
_SUGGESTED = "i.source = 'auto' AND i.subscribed = 0 AND i.dismissed_at IS NULL"

# Newest content first, which is what "is there anything to read" asks. Sorting
# on n_hits instead ranked by how broad a query was: Coffee's 1209 hits sat at
# the top for months whether or not anything had happened in them. MAX(m.ts) is
# NULL for an interest with no hits, and SQLite sorts NULLs last under DESC,
# which is where a silent one belongs.
_CARDS_ORDER = "last_ts DESC, i.label"


async def _interest_cards(db, where: str, order: str, archived: bool = False,
                          params: tuple = ()) -> list[InterestCard]:
    async with db.execute(
            _CARDS_SQL.format(hidden=_hit_hidden(archived), where=where,
                              order=order), params) as cur:
        rows = await cur.fetchall()
    return [InterestCard(**dict(r) | {"subscribed": bool(r["subscribed"]),
                                      "expand_failed": bool(r["expand_failed"]),
                                      "judging": r["interest_id"] in _judging})
            for r in rows]


@app.get("/api/interests", response_model=InterestPage, dependencies=_AUTH_DEPS)
async def list_interests(
    archived: bool = Query(False, description="count archived/snoozed hits too"),
    db: aiosqlite.Connection = Depends(reader),
) -> InterestPage:
    cards = await _interest_cards(
        db, "i.subscribed = 1 AND i.dismissed_at IS NULL", _CARDS_ORDER, archived)
    # Suggestions run through the same query, so a preview's verdicts show up as
    # a count without a second code path. Zero until the reader opens one, which
    # also means they stay in label order until one is previewed.
    suggestions = await _interest_cards(db, _SUGGESTED, _CARDS_ORDER, archived)
    # Retry any name the model could not produce earlier. Fire-and-forget, so
    # this response still carries the un-named cards. The next one has the names.
    await _name_unnamed()
    return InterestPage(interests=cards, total=len(cards), suggestions=suggestions)


@app.get("/api/interests/{interest_id}", response_model=InterestDetail,
         dependencies=_AUTH_DEPS)
async def interest_detail(
    interest_id: int,
    archived: bool = Query(False, description="include archived/snoozed hits"),
    limit: int = Query(25, le=100, description="cards, not messages"),
    db: aiosqlite.Connection = Depends(reader),
) -> InterestDetail:
    i = await _interest_or_404(db, interest_id)
    preview = await _maybe_preview(db, i)
    # Over-fetch: `limit` counts CARDS and a whole thread collapses into one, so
    # the hit budget has to exceed it. 8x covers the worst run seen (an employer
    # thread with 11 consecutive matches) without reading the whole feed.
    async with db.execute(f"""
        SELECT h.msg_id, m.chat_id, m.thread_id, CAST(m.ts AS INTEGER) AS ts,
               m.content_hash, LENGTH(COALESCE(m.text, m.caption)) AS n_chars,
               h.reason, f.label AS relevant, f.reason AS feedback_reason
        FROM interest_hits h
        JOIN messages m ON m.msg_id = h.msg_id
        LEFT JOIN interest_feedback f ON f.interest_id = h.interest_id
             AND f.msg_id = h.msg_id
        WHERE h.interest_id = ? AND h.version = ? AND h.verdict = 1
          {_hit_hidden(archived)}
        ORDER BY m.ts DESC
        LIMIT ?""", (interest_id, i["version"], limit * 8)) as cur:
        hits = await cur.fetchall()

    # One card per conversation (design §3): Eight hits in the same discussion
    # are one thing to read, not eight. A thread IS that unit, so every hit in a
    # thread lands on one card however far apart the matches fall: The time
    # window alone split 21% of matched threads across several cards, which read
    # as the same match arriving over and over. An un-threaded chat has no such
    # unit and keeps the window. Rows are newest-first, so each group's first hit
    # is its newest, and dict order makes the cards newest-first too.
    runs: dict[object, list] = {}
    seen_hash: set[str] = set()
    open_run: dict[str, tuple[object, int]] = {}  # chat_id -> (key, its last ts)
    for h in hits:
        # Announcements get cross-posted verbatim to several groups. Each copy
        # matches, and they read as one item repeated. Only collapse bodies long
        # enough to be an announcement: Short ones ("Sind am Spielplatz") repeat
        # by coincidence and really are separate messages.
        if h["content_hash"] and (h["n_chars"] or 0) >= _DUP_CHARS:
            if h["content_hash"] in seen_hash:
                continue
            seen_hash.add(h["content_hash"])
        if h["thread_id"] is not None:
            key: object = ("thread", h["thread_id"])
        else:
            prev = open_run.get(h["chat_id"])
            key = (prev[0] if prev and prev[1] - h["ts"] <= _HIT_GAP_SEC
                   else ("chat", h["chat_id"], h["msg_id"]))
            open_run[h["chat_id"]] = (key, h["ts"])
        runs.setdefault(key, []).append(h)

    media_cutoff = int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400
    cards = []
    for run in list(runs.values())[:limit]:
        newest = run[0]
        msgs = await _run_messages(db, newest["chat_id"], run, media_cutoff)
        cards.append(HitCard(
            chat_id=newest["chat_id"],
            chat_name=msgs[0].chat_name if msgs else None,
            thread_id=newest["thread_id"], ts=newest["ts"],
            match_ids=[h["msg_id"] for h in run],
            reason=newest["reason"],
            relevant=None if newest["relevant"] is None
                     else bool(newest["relevant"]),
            feedback_reason=newest["feedback_reason"],
            messages=msgs))

    # Both counts in one pass, because the archived one is what tells an empty
    # feed apart from a dealt-with one (decision 1). Archiving a CHAT marks every
    # message in it, so a backfill into long-archived history is invisible by
    # default: On this corpus 2,358 of 3,580 accepts are hidden, and the employer
    # interest shows 2 of its 41. Without the number the page says "nothing
    # matched" over 39 messages it found and the reader rewords prose that was
    # never the problem.
    async with db.execute(f"""
        SELECT COUNT(*), SUM(NOT {triage_sql.MSG_HIDDEN}) FROM interest_hits h
        JOIN messages m ON m.msg_id = h.msg_id
        WHERE h.interest_id = ? AND h.version = ? AND h.verdict = 1""",
            (interest_id, i["version"])) as cur:
        n_all, n_visible = await cur.fetchone()
    n_hits = n_all if archived else (n_visible or 0)

    return InterestDetail(
        interest_id=i["interest_id"], label=i["label"],
        description=i["description"], subscribed=bool(i["subscribed"]),
        version=i["version"], n_hits=n_hits, cards=cards,
        n_archived=n_all - (n_visible or 0),
        preview=preview, preview_cap=INTEREST_PREVIEW,
        expand_failed=i["expand_failed_version"] == i["version"],
        judging=interest_id in _judging)


def _title_sync(description: str) -> str | None:
    """One short-title call. For a worker thread: The genai client is sync."""
    import interests as interests_mod

    client = interests_mod._client()
    if client is None:
        return None
    spent_before = genai_usage.snapshot()
    try:
        return interests_mod.title_for(client, description)
    finally:
        genai_usage.log_report("interest title", since=spent_before)


async def _label_for(description: str) -> str | None:
    """The interest's list title, named by the model in a few words.

    Awaited in the request, unlike the judging pass: It is ONE cheap call
    (~$0.00002, well under a second), so the card arrives already named instead
    of renaming itself under the reader a moment later.

    None when the call cannot run, and that is the whole answer: The interest
    keeps no name, the card drops its title line and shows the prose, and
    `_name_unnamed` tries again on the next read. This used to fall back to the
    description truncated to 48 characters, which is how "SpaceX" became
    "Anything about SpaceX: Launches, Starship…" (decision 28)."""
    try:
        return await asyncio.to_thread(_title_sync, description)
    except Exception:
        logger.exception("interest title call failed")
        return None


_naming = False


async def _name_unnamed() -> None:
    """Name any interest still missing a title, in the background.

    The naming call is the one part of creating an interest that can fail
    without the reader doing anything wrong, and there is no box to type a name
    into (decision 28), so a failure has to heal itself rather than sit there.
    Reading the list is the trigger, since that is where a missing name shows.

    Not awaited, and the list does not wait for it: An un-named card is already
    readable, so there is nothing to hold the response open for."""
    global _naming
    if _naming:
        return
    db = app.state.db
    async with db.execute(
        "SELECT interest_id, description FROM interests "
        "WHERE label IS NULL AND description IS NOT NULL AND dismissed_at IS NULL"
    ) as cur:
        todo = await cur.fetchall()
    if not todo:
        return
    _naming = True

    async def _run():
        global _naming
        try:
            for r in todo:
                title = await _label_for(r["description"])
                if not title:
                    continue
                # `label IS NULL` again: An edit may have named it meanwhile, and
                # that name is newer than this one. Spend is reported per call by
                # _title_sync.
                async with write_tx(app.state) as w:
                    await w.execute(
                        "UPDATE interests SET label = ? "
                        "WHERE interest_id = ? AND label IS NULL",
                        (title, r["interest_id"]))
        except Exception:
            logger.exception("naming pass failed")
        finally:
            _naming = False
            # Wake the open list. Nothing else would: The names land in the DB
            # after the response that triggered this went out, and the list has
            # no reason to ask again, so without this the reader stares at
            # un-named cards until they reload by hand. Safe against a loop: The
            # refetch finds nothing left to name and returns before publishing.
            app.state.events.publish({"type": "interest"})

    asyncio.create_task(_run())


@app.post("/api/interests", response_model=InterestCard, dependencies=_AUTH_DEPS)
async def create_interest(body: InterestIn) -> InterestCard:
    """Create an interest and start judging its newest candidates immediately.

    Without the first pass a new interest reads as broken: It sits empty until
    the nightly run, which is the wrong feedback for a query you just wrote and
    want to tune. The pass is capped and runs in the background."""
    label = await _label_for(body.description)
    async with write_tx(app.state) as db:
        cur = await db.execute(
            "INSERT INTO interests (label, description, source, subscribed) "
            "VALUES (?, ?, 'user', 1)", (label, body.description))
    interest_id = cur.lastrowid
    await _kick_pass(interest_id)
    return InterestCard(
        interest_id=interest_id, label=label,
        description=body.description, subscribed=True,
        n_hits=0, last_ts=None, judging=interest_id in _judging)


@app.patch("/api/interests/{interest_id}", response_model=InterestCard,
           dependencies=_AUTH_DEPS)
async def update_interest(interest_id: int, body: InterestIn) -> InterestCard:
    """Edit an interest. Changing the prose bumps `version`, which invalidates the
    cached terms and every verdict: The description IS the judge's instruction, so
    a reworded interest is a different question and its old answers do not carry.

    The labels in interest_feedback deliberately survive this: They are what says
    whether the rewording was an improvement (decision 13).

    Leaves `subscribed` alone: Taking an interest up is POST /{id}/track, which
    does it without the version bump this endpoint applies."""
    db = app.state.db
    i = await _interest_or_404(db, interest_id)
    reworded = body.description != (i["description"] or "")
    # A name is derived from the prose, so rewording the prose re-derives it,
    # there is no typed name to preserve (decision 28). Only on a rewording,
    # though: A PATCH that changes nothing should not spend a call.
    label = await _label_for(body.description) if reworded else i["label"]
    async with write_tx(app.state) as w:
        await w.execute(
            "UPDATE interests SET label = ?, description = ?, "
            "version = version + ? WHERE interest_id = ?",
            (label, body.description, 1 if reworded else 0, interest_id))
    # Re-read rather than guess: A rewording just invalidated every verdict, so
    # the honest count is whatever survived at the NEW version: Zero until the
    # next interests run re-judges.
    async with db.execute(f"""
        SELECT COUNT(m.msg_id), CAST(MAX(m.ts) AS INTEGER)
        FROM interests i
        LEFT JOIN interest_hits h ON h.interest_id = i.interest_id
             AND h.version = i.version AND h.verdict = 1
        LEFT JOIN messages m ON m.msg_id = h.msg_id{_hit_hidden(False)}
        WHERE i.interest_id = ?""", (interest_id,)) as cur:
        n_hits, last_ts = await cur.fetchone()
    # A rewording just emptied the feed, so it needs the same immediate pass a new
    # interest gets: Tuning the prose is the whole point of editing it, and a
    # blank screen until tomorrow makes that loop unusable.
    if reworded and i["subscribed"]:
        await _kick_pass(interest_id)
    return InterestCard(
        interest_id=interest_id, label=label, description=body.description,
        subscribed=bool(i["subscribed"]), n_hits=n_hits, last_ts=last_ts,
        expand_failed=(not reworded
                       and i["expand_failed_version"] == i["version"]),
        judging=interest_id in _judging)


@app.delete("/api/interests/{interest_id}", dependencies=_AUTH_DEPS)
async def delete_interest(interest_id: int) -> dict:
    async with write_tx(app.state) as db:
        await _interest_or_404(db, interest_id)
        # Delete the children by hand even though the lifespan connection now sets
        # `PRAGMA foreign_keys = ON` and schema.sql declares ON DELETE CASCADE: It
        # costs nothing and still holds if a future connection forgets the pragma,
        # which is exactly how this stranded terms and verdicts before.
        for t in ("interest_feedback", "interest_hits", "interest_terms",
                  "interests"):
            await db.execute(f"DELETE FROM {t} WHERE interest_id = ?",
                             (interest_id,))
    return {"deleted": interest_id}


@app.post("/api/interests/{interest_id}/track", response_model=InterestCard,
          dependencies=_AUTH_DEPS)
async def track_interest(interest_id: int) -> InterestCard:
    """Take up a suggestion, and judge it immediately like any new interest.

    Deliberately not the PATCH above: That takes the full prose and bumps
    `version` whenever it differs, so a client echoing a suggestion's own text
    back would throw away every cached verdict over a stray space. Promotion
    changes who the row belongs to, not what the judge reads."""
    async with write_tx(app.state) as db:
        i = await _interest_or_404(db, interest_id)
        # Clear any tombstone too: Tracking a subject the reader once turned down
        # is a change of mind, and leaving the mark would hide it from the list
        # it just joined.
        await db.execute(
            "UPDATE interests SET subscribed = 1, dismissed_at = NULL "
            "WHERE interest_id = ?", (interest_id,))
    if not i["subscribed"]:
        await _kick_pass(interest_id)
    return (await _interest_cards(
        db, "i.interest_id = ?", "i.label", params=(interest_id,)))[0]


@app.post("/api/interests/{interest_id}/dismiss", dependencies=_AUTH_DEPS)
async def dismiss_interest(interest_id: int) -> dict:
    """Turn a suggestion down for good. The row stays: suggest_interests.py reads
    `dismissed_at` as "this subject was rejected", and deleting it instead would
    have tonight's clustering offer the same label again."""
    async with write_tx(app.state) as db:
        await _interest_or_404(db, interest_id)
        await db.execute(
            "UPDATE interests SET dismissed_at = datetime('now') "
            "WHERE interest_id = ?", (interest_id,))
    return {"dismissed": True}


@app.delete("/api/interests/{interest_id}/dismiss", dependencies=_AUTH_DEPS)
async def undismiss_interest(interest_id: int) -> dict:
    """Undo a dismissal. Worth having because the tombstone is permanent: Without
    this, one mis-tap retires a subject until someone edits the DB by hand."""
    async with write_tx(app.state) as db:
        await _interest_or_404(db, interest_id)
        await db.execute(
            "UPDATE interests SET dismissed_at = NULL WHERE interest_id = ?",
            (interest_id,))
    return {"dismissed": False}


@app.post("/api/interests/{interest_id}/feedback", dependencies=_AUTH_DEPS)
async def set_interest_feedback(interest_id: int, body: FeedbackIn) -> dict:
    """Record the reader's own verdict on a card: The ground truth `ut
    interests-score` measures the judge against. Idempotent. Re-marking replaces,
    and `relevant: null` clears.

    Stored at the interest's CURRENT version for debugging, but keyed without it,
    so the label outlives every re-judge (decision 13).

    `reason` overwrites on re-marking, including with nothing: The reader is
    saying why THIS verdict is wrong, so a stale sentence from a previous one
    would be worse than none."""
    async with write_tx(app.state) as db:
        i = await _interest_or_404(db, interest_id)
        if not body.msg_ids:
            raise HTTPException(400, "no msg_ids")
        if body.relevant is None:
            await db.executemany(
                "DELETE FROM interest_feedback WHERE interest_id = ? AND msg_id = ?",
                [(interest_id, m) for m in body.msg_ids])
        else:
            reason = (body.reason or "").strip() or None
            await db.executemany(
                "INSERT INTO interest_feedback "
                "(interest_id, msg_id, label, reason, at_version)"
                " VALUES (?,?,?,?,?) ON CONFLICT(interest_id, msg_id) DO UPDATE SET "
                "label = excluded.label, reason = excluded.reason, "
                "at_version = excluded.at_version, created_at = datetime('now')",
                [(interest_id, m, int(body.relevant), reason, i["version"])
                 for m in body.msg_ids])
    return {"interest_id": interest_id, "msg_ids": body.msg_ids,
            "relevant": body.relevant}


@app.get("/api/interests/{interest_id}/terms", response_model=list[InterestTerm],
         dependencies=_AUTH_DEPS)
async def interest_terms(
    interest_id: int, db: aiosqlite.Connection = Depends(reader),
) -> list[InterestTerm]:
    """Debug only, behind the UI's debug flag (decision 15). Same numbers as
    `ut interests-terms`, recomputed here because that lives in interests.py on
    sync sqlite3: Importing it would drag the Gemini client into the web
    process for fifteen lines of SQL."""
    i = await _interest_or_404(db, interest_id)
    async with db.execute(
        "SELECT term FROM interest_terms WHERE interest_id = ? AND version = ?",
        (interest_id, i["version"])) as cur:
        terms = [r[0] for r in await cur.fetchall()]

    judged: dict[str, set[int]] = {}
    accepted: dict[str, set[int]] = {}
    for t in terms:
        bare = t[:-1] if t.endswith("*") else t
        # Mirrors interests.fts_query: Quote the term so punctuation can't read as
        # FTS syntax, and keep a trailing * OUTSIDE the quotes (the prefix form).
        q = f'"{bare.replace(chr(34), "")}"' + ("*" if t.endswith("*") else "")
        async with db.execute(
            "SELECT h.msg_id, h.verdict FROM messages_fts f "
            "JOIN interest_hits h ON h.msg_id = f.rowid "
            "WHERE messages_fts MATCH ? AND h.interest_id = ? AND h.version = ?",
            (q, interest_id, i["version"])) as cur:
            rows = await cur.fetchall()
        judged[t] = {r[0] for r in rows}
        accepted[t] = {r[0] for r in rows if r[1]}

    def _alone(sets: dict[str, set[int]]) -> dict[str, int]:
        """Per term, the messages in its set no other term's set holds."""
        seen: dict[int, int] = {}
        for s in sets.values():
            for m in s:
                seen[m] = seen.get(m, 0) + 1
        return {t: sum(1 for m in s if seen[m] == 1) for t, s in sets.items()}

    only, cost = _alone(accepted), _alone(judged)
    out = [InterestTerm(term=t, judged=len(judged[t]), accepted=len(accepted[t]),
                        only=only[t], cost=cost[t])
           for t in terms]
    return sorted(out, key=lambda s: (s.only, s.accepted))


@app.get("/api/contacts", dependencies=_AUTH_DEPS)
async def contact_names(db: aiosqlite.Connection = Depends(reader)) -> dict[str, str]:
    """The id -> display-name map, so the UI never has to render a raw WhatsApp id.

    Two key spaces share the map, and they cannot collide: A bare `jid_key`
    (digits: A phone number or a LID) and a full `chat_id` (always contains '@').
      - jid_key resolves @-mentions embedded in message text (`@157300000003622`)
        and senders that arrived unresolved.
      - chat_id resolves a chat's title, which is what lets a drill-down paint its
        header immediately instead of flashing the JID while its own request is in
        flight: Including on a cold load of a bookmarked URL, where no chat list
        has been fetched to borrow the name from.

    A few thousand pairs, effectively static within a session, so the client
    fetches it once and caches it indefinitely. See web/src/lib/contacts.tsx."""
    out: dict[str, str] = {}
    async with db.execute(
        "SELECT jid_key, name FROM contacts WHERE name IS NOT NULL AND name <> ''") as cur:
        async for jid_key, name in cur:
            out[jid_key] = name
    async with db.execute(
        f"SELECT chat_id, {_chat_name_sql('chats')} AS name FROM chats") as cur:
        async for chat_id, name in cur:
            if name:
                out[chat_id] = name
    return out


@app.get("/api/emoji", dependencies=_AUTH_DEPS)
async def top_emoji(
    limit: int = Query(emoji_stats.TOP_N, ge=1, le=64),
    db: aiosqlite.Connection = Depends(reader),
) -> list[str]:
    """The emoji the reaction picker offers, best first: The ones I react with, by
    how often I do, then the rest of the archive's by how often anyone does.

    Counted from reactions alone, not from emoji typed into message text: This
    list predicts a reaction, so only reactions are evidence for it. A plain read
    of `emoji_usage`. The counting lives in emoji_stats (migrate.py recounts,
    the send path bumps the one emoji I just picked). Short of `limit` only on an
    archive with almost no reactions in it: The client fills any remainder with
    WhatsApp's defaults. See web/src/components/Composer.tsx."""
    async with db.execute(emoji_stats.TOP_SQL, (limit,)) as cur:
        return [r[0] async for r in cur]


# How many names the @-picker can offer. A group with more speakers than this is
# one where you scroll a roster rather than skim it, and the picker filters as you
# type anyway.
_CHAT_PEOPLE_MAX = 200


@app.get("/api/chats/{chat_id}/people", dependencies=_AUTH_DEPS)
async def chat_people(
    chat_id: str, db: aiosqlite.Connection = Depends(reader),
) -> list[dict]:
    """Who can be @-mentioned in this chat: Everyone who has spoken in it, most
    recent first, as bare id + name.

    Anyone who has SPOKEN, rather than the group's roster: WhatsApp hands the
    bridge a member list only for groups it has re-fetched, while the archive
    always knows who has actually written something, which is also the shorter
    and more useful list to pick from.

    The bare id is what goes into the message text (`@<digits>`), matching how
    the archive already stores an incoming mention. See _mention_jids for the
    other half."""
    bare = "substr(m.sender_jid, 1, instr(m.sender_jid, '@') - 1)"
    async with db.execute(
        f"""SELECT {bare} AS id,
                   COALESCE({_sender_name_sql()}, {bare}) AS name,
                   m.sender_jid LIKE '%@lid' AS lid,
                   MAX(m.ts) AS last
            FROM messages m {_sender_joins()}
            WHERE m.chat_id = ? AND m.from_me = 0
              AND m.sender_jid IS NOT NULL AND instr(m.sender_jid, '@') > 1
            GROUP BY id
            ORDER BY last DESC
            LIMIT ?""",
        (chat_id, _CHAT_PEOPLE_MAX)) as cur:
        rows = await cur.fetchall()
    # Someone who wrote before WhatsApp re-addressed the group by LID shows up
    # under both ids, and the archive has nothing that links the two. The same
    # name in one chat is the same person, so drop the phone id: It is the old
    # one, and a phone JID for someone WhatsApp knows as a LID pings nobody.
    lid_names = {r["name"] for r in rows if r["lid"]}
    return [{"id": r["id"], "name": r["name"]} for r in rows
            if r["lid"] or r["name"] not in lid_names]


@app.get("/api/chats", response_model=ChatPage, dependencies=_AUTH_DEPS)
async def list_chats(
    unread: bool = Query(False, description="only chats with WhatsApp-native unread"),
    limit: int = Query(1000, le=2000),
    offset: int = Query(0, ge=0),
    db: aiosqlite.Connection = Depends(reader),
) -> ChatPage:
    """All chats with any visible messages, pinned first, then
    most-recently-active first. In-scope
    (large group) chats carry `threaded=1` and drill into threads. The rest are
    1:1s/small groups that drill into their raw messages.

    `last_ts` and `preview` describe one MESSAGE (not a thread), so un-threaded
    chats sort correctly too, and it is the newest message the drill-down will
    actually show rather than the newest one there is. A row must not date and
    preview itself off something the chat then hides: See chat_stats.shown_ts_sql
    for what picks it and why the list sorts by it too."""
    # Correlated per-chat counts (unaffected by the threads fan-out below).
    unread_expr = ("(SELECT COUNT(*) FROM messages m "
                   "WHERE m.chat_id = c.chat_id AND m.wa_unread = 1)")
    # `snooze_until` carries the wake time so the Snoozed view can show it.
    # `sort_ts` re-sorts a chat that already woke on its own (see woke_at_sql).
    unread_filter = f"AND {unread_expr} > 0" if unread else ""
    # The app's own unread count for an un-threaded chat: messages you haven't
    # dealt with. A threaded chat badges its unread THREADS (n_threads) instead,
    # so report 0 there: The client doesn't render it, and it keeps the two
    # badges from ever disagreeing.
    open_expr = f"CASE WHEN c.in_scope = 1 THEN 0 ELSE {chat_stats.n_open_sql()} END"
    # Hide WhatsApp status-update pseudo-chats from the list: They aren't
    # conversations. Their messages are surfaced (interleaved) inside the
    # contact's real 1:1 chat via the ChatMessages "Status" toggle instead.
    no_status = f"AND NOT ({_status_chat_sql()})"
    await _settle_chat_stats()
    rows_sql = f"""
        {_CS_WITH}
        SELECT c.chat_id, {_chat_name_sql()} AS name, c.n_participants,
               c.n_members, c.in_scope AS threaded,
               SUM(CASE WHEN t.thread_id IS NOT NULL AND {_listed_sql()}
                        THEN 1 ELSE 0 END) AS n_threads,   -- unread threads
               {open_expr} AS n_open,             -- unread messages (un-threaded)
               {unread_expr} AS n_unread,
               cs.n_vis AS n_msgs,
               {_SHOWN_TS} AS last_ts,
               MAX(COALESCE({_SHOWN_TS}, 0),
                   COALESCE({chat_stats.woke_at_sql()}, 0)) AS sort_ts,
               {chat_stats.archived_sql()} AS archived,
               {chat_stats.snoozed_sql()} AS snoozed,
               {chat_stats.wake_at_sql()} AS snooze_until,
               SUBSTR(pm.text, 1, {_PREVIEW_CHARS}) AS preview,
               {_sender_name_sql("pm", "pcj", "pct")} AS preview_sender,
               COALESCE(pm.from_me, 0) AS preview_from_me,
               {_pinned_sql()} AS pinned
        FROM chats c {_CS_JOIN}
        {_PREVIEW_JOIN}
        LEFT JOIN threads t ON t.chat_id = c.chat_id
        WHERE 1 {unread_filter} {no_status}
        GROUP BY c.chat_id
        ORDER BY pinned DESC, sort_ts DESC, n_msgs DESC
        LIMIT ? OFFSET ?
    """
    async with db.execute(rows_sql, (limit, offset)) as cur:
        rows = await cur.fetchall()
    async with db.execute(
        f"SELECT COUNT(*) FROM chats c JOIN chat_stats cs ON cs.chat_id = c.chat_id "
        f"WHERE 1 {unread_filter} {no_status}") as cur:
        total = (await cur.fetchone())[0]
    return ChatPage(chats=[ChatCard(**dict(r)) for r in rows], total=total)


def _thread_card_select(hiding: bool = False) -> str:
    """Everything a thread card renders, as one fragment so no two callers drift
    into saying different things about the same thread.

    `hiding` is for the conversation feed, the only caller with a LENS: The card
    stands in front of its messages, so it tallies and credits exactly the ones
    that lens shows, never claiming 6 messages and 4 people over a feed (and a
    drill-down) showing 3 and 2. Every count in the app is a count of what is on
    screen: The chat list badges open threads, the chat header counts visible
    messages under the lens.

    `n_done` is the other half of that split: The messages the lens is holding
    back. The feed needs both, because how BIG a thread is and how much of it is
    on screen are different questions and only the first should decide whether it
    gets a card at all (the design port, "The count that picks the side is
    the thread's, not the window's")."""
    lens = f" AND NOT {_MSG_HIDDEN}" if hiding else ""
    return f"""
        SELECT t.thread_id, t.chat_id, {_chat_name_sql()} AS chat_name,
               t.label, t.summary,
               CAST(t.start_ts AS INTEGER) AS start_ts,
               CAST(t.end_ts AS INTEGER) AS end_ts,
               {_thread_visible("t", lens)} AS n_msgs,
               {_thread_visible("t", f" AND {_MSG_HIDDEN}") if hiding else "0"} AS n_done,
               {_n_senders(lens)} AS n_senders,
               {_THREAD_UNREAD} AS n_unread,
               {_top_senders(lens)} AS top_senders,
               {_vip(lens)} AS vip,
               {_PREVIEW} AS preview,
               {_archived_sql()} AS archived
        FROM threads t
        JOIN chats c ON c.chat_id = t.chat_id"""


def _tick_status(r) -> str | None:
    """WhatsApp's outbound ticks for one of my messages, or None for "unknown".

    None is a real answer, not a fallback. Receipts only exist for messages the
    bridge was live for (see db/schema.sql message_receipts), and a single grey
    check on years of history would read as "never delivered": A claim we can't
    make. So a message we have no receipt knowledge about gets no ticks at all.

    In a group WhatsApp waits for EVERYONE before it upgrades the ticks, so the
    counts are compared against the recipient count. When we don't know the group's
    size (n_recipients = 0) any recipient counts, which is the best we can say.
    Partial delivery in a group stays "sent", exactly as WhatsApp renders it."""
    if not r["from_me"]:
        return None
    read, delivered = r["read_count"] or 0, r["delivered_count"] or 0
    expected = r["n_recipients"] or 0
    if read and (not expected or read >= expected):
        return "read"
    if delivered and (not expected or delivered >= expected):
        return "delivered"
    if read or delivered or r["live_sent"]:
        return "sent"
    return None


def _message_out(r, media_cutoff: int) -> MessageOut:
    """Row → MessageOut, applying the media age/pending placeholders. Shared by
    the thread and raw-chat message views so both render media identically."""
    return MessageOut(
        msg_id=r["msg_id"], chat_id=r["chat_id"], thread_id=r["thread_id"],
        chat_name=r["chat_name"],
        sender=r["sender"], from_me=bool(r["from_me"]), ts=r["ts"],
        body=r["body"], is_media=bool(r["is_media"]), media_path=r["media_path"],
        mime=r["mime"], media_kind=r["media_kind"],
        # Three distinct "no bytes to show" cases, in precedence order: The source
        # never had the file (missing: Permanent), we purged it as too old
        # (removed), or it's still on its way (pending).
        media_missing=bool(r["media_missing"]),
        media_removed=(bool(r["is_media"]) and not r["media_missing"]
                       and r["ts"] < media_cutoff),
        media_pending=(bool(r["is_media"]) and not r["media_missing"]
                       and r["media_path"] is None
                       and not r["has_media_bytes"] and r["ts"] >= media_cutoff),
        archived=bool(r["archived"]),
        saved=bool(r["saved"]),
        is_status=bool(r["is_status"]),
        reactable=bool(r["reactable"]),
        stanza_id=r["stanza_id"],
        reactions=[ReactionOut(**x) for x in json.loads(r["reactions"] or "[]")],
        reply_to_id=r["reply_to_id"],
        reply_sender=r["reply_sender"],
        reply_from_me=None if r["reply_from_me"] is None else bool(r["reply_from_me"]),
        reply_body=r["reply_body"],
        reply_is_media=bool(r["reply_is_media"]),
        status=_tick_status(r),
        delivered_count=r["delivered_count"] or 0,
        read_count=r["read_count"] or 0,
        n_recipients=r["n_recipients"] or 0,
        transcript=r["transcript"],
        transcript_lang=r["transcript_lang"],
        transcript_words=r["transcript_words"] or 0,
        transcript_summary=r["transcript_summary"],
        image_description=r["image_description"],
        image_text=r["image_text"],
    )


# The message SELECT shared by thread_detail and chat_messages: Resolves sender
# names, the display body, and whether servable media bytes exist. `{where}` is
# the row filter (by thread or by chat). Value-less rows are dropped either way.
_MSG_SELECT = f"""
    SELECT m.msg_id, m.chat_id, m.thread_id, {_chat_name_sql()} AS chat_name,
           -- Sender name (see _sender_name_sql), falling back: For an incoming
           -- message in a non-group chat (1:1 or a `@status` feed), where the iOS
           -- backup stores an empty sender: To the chat's own name/contact (the
           -- only other party). Excludes groups (@g.us), where an empty sender
           -- can't be attributed to any single member.
           COALESCE(
             {_sender_name_sql()},
             CASE WHEN m.from_me = 0 AND m.chat_id NOT LIKE '%@g.us'
                  THEN {_chat_name_sql()} END
           ) AS sender, m.from_me,
           CAST(m.ts AS INTEGER) AS ts, {_BODY} AS body,
           -- Mime: the message's own (phone path), else the cached preview's,
           -- wa-web rows carry no mime, so without the fallback their images
           -- render as generic attachments instead of inline.
           m.is_media, m.media_path, m.media_kind, m.media_missing,
           COALESCE(NULLIF(m.mime, ''), mc.mime) AS mime,
           (mc.msg_id IS NOT NULL) AS has_media_bytes,
           (sv.msg_id IS NOT NULL) AS saved,
           -- Marked done. Always 0 under the default lens (those rows are
           -- filtered out); with the lens off it is what dims the message and
           -- turns `e` on it into an un-archive.
           ({_MSG_ARCHIVED}) AS archived,
           ({_status_chat_sql('m.chat_id')}) AS is_status,
           -- Can we address a native reply/reaction to this message? Only if we
           -- recovered its full stanza id (see repair_stanza_ids.py). Drives the
           -- q/r affordances; without it r falls back to a quoted plain send.
           (m.stanza_id IS NOT NULL) AS reactable, m.stanza_id,
           -- Emoji reactions, grouped emoji→count (most-used first) as a JSON
           -- array, each carrying the people behind it.
           --
           -- Only the live bridge records a reactor (a JID). The backup path puts
           -- the reaction's own key id in that column, which names nobody
           -- (repair_stanza_ids.import_reactions), so anything without an `@` is
           -- handed over as a null id and the app says "Someone". `mine` is the
           -- one thing known on both roads, and it is what lets a click take my
           -- own reaction back rather than re-send it.
           (SELECT json_group_array(
                     json_object('emoji', emoji, 'count', c, 'mine', mine,
                                 'actors', json(actors)))
              FROM (SELECT emoji, COUNT(*) AS c, MAX(from_me) AS mine,
                           json_group_array(json_object(
                             'id', {_bare_jid_sql('actor')},
                             'me', from_me)) AS actors
                    FROM reactions rx
                    WHERE rx.msg_id = m.msg_id
                    GROUP BY emoji ORDER BY c DESC, emoji)) AS reactions,
           -- Outbound ticks (from_me only): how many DISTINCT recipients have got
           -- it and how many have opened it. 'played' (a voice note or view-once
           -- opened) counts as read: WhatsApp shows the same blue ticks.
           (SELECT COUNT(DISTINCT actor) FROM message_receipts mr
              WHERE mr.msg_id = m.msg_id AND mr.kind = 'delivered') AS delivered_count,
           (SELECT COUNT(DISTINCT actor) FROM message_receipts mr
              WHERE mr.msg_id = m.msg_id AND mr.kind IN ('read', 'played')) AS read_count,
           -- How many people the counts above are measured against, since WhatsApp
           -- only turns the ticks blue once EVERYONE has read. A group's current
           -- size minus me; 1 for a 1:1. 0 means we don't know the size, and
           -- _tick_status falls back to "anyone" rather than inventing a threshold.
           CASE WHEN m.chat_id LIKE '%@g.us'
                THEN MAX(COALESCE(c.n_members, 0) - 1, 0) ELSE 1 END AS n_recipients,
           -- Did we watch this message go out? Only the live paths set received_ts
           -- on a wa-web row (bridge/shape.go), so this separates a send still
           -- waiting for its first receipt from one that predates receipt capture
           -- entirely: The latter gets no ticks at all rather than a wrong one.
           (m.source = 'wa-web' AND m.received_ts IS NOT NULL) AS live_sent,
           -- Reply/quote: the parent message (same chat, by stanza id) for the
           -- quoted-preview block. reply_body falls back to the snippet stored
           -- with the reply when the parent isn't in the archive; sender name
           -- resolves like the main sender above.
           rq.msg_id AS reply_to_id, rq.from_me AS reply_from_me,
           COALESCE(rq.is_media, 0) AS reply_is_media,
           COALESCE(
             {_sender_name_sql("rq", "rcj", "rct")},
             CASE WHEN rq.from_me = 0 AND m.chat_id NOT LIKE '%@g.us'
                  THEN {_chat_name_sql()} END
           ) AS reply_sender,
           CASE WHEN m.reply_key_id IS NOT NULL THEN COALESCE(
             NULLIF(TRIM(rq.text), ''), NULLIF(TRIM(rq.caption), ''),
             NULLIF(TRIM(m.quoted_data), '')
           ) END AS reply_body,
           -- A voice message read instead of listened to (transcribe_voice.py).
           -- `text` is NULL for one that failed, so the client shows nothing
           -- rather than a toggle that opens onto empty.
           vt.text AS transcript, vt.lang AS transcript_lang,
           COALESCE(vt.n_words, 0) AS transcript_words,
           vt.summary AS transcript_summary,
           im.description AS image_description, im.text AS image_text
    FROM messages m
    JOIN chats c ON c.chat_id = m.chat_id
    {_sender_joins()}
    LEFT JOIN media_cache mc ON mc.msg_id = m.msg_id
    LEFT JOIN saved_messages sv ON sv.msg_id = m.msg_id
    LEFT JOIN voice_transcripts vt ON vt.msg_id = m.msg_id
    LEFT JOIN image_descriptions im ON im.msg_id = m.msg_id
    -- Resolve the reply target via a scalar subquery: (chat_id, key_id) is 1:1
    -- for modern messages, but a pre-2016 reused-id artifact means a plain join
    -- could fan out: Pick the earliest match deterministically instead.
    LEFT JOIN messages rq ON m.reply_key_id IS NOT NULL AND rq.msg_id = (
      SELECT r.msg_id FROM messages r
      WHERE r.chat_id = m.chat_id AND r.key_id = m.reply_key_id
      ORDER BY r.msg_id LIMIT 1)
    {_sender_joins("rq", "rcj", "rct")}
    WHERE {{where}}
      -- Drop value-less rows (system/protocol notices, media we never got with
      -- no text): They'd render as empty cards. Keep any media or any text, but
      -- never system notifications (is_meta), matching _VISIBLE_MSG above.
      AND m.is_meta = 0 AND (m.is_media = 1 OR {_BODY} IS NOT NULL)
"""


async def _status_sibling_ids(db, chat_id: str) -> list[str]:
    """The status-feed pseudo-chats belonging to the 1:1 chat `<phone>@s.whatsapp.net`.

    Two addressings, so two lookups. The classic one shares the bare phone
    (49…@s.whatsapp.net ↔ 49…@status) and needs no query. The LID one is keyed by
    the contact's LID (…@lid.status), which the phone JID doesn't contain: We
    bridge the two through `contacts.phone`, which both the phone-keyed and the
    LID-keyed row carry. Without this the LID feed has nowhere to surface: It's
    hidden from the chat list like every status chat, but never interleaved."""
    phone_key = chat_id[: -len("@s.whatsapp.net")]
    ids = [phone_key + "@status"]
    # Match real `@lid.status` chats rather than synthesizing an id from every
    # contact row sharing the phone: Several rows can (the addressbook keys the
    # same person by LID, bare digits, and formatted number), and only one is a
    # LID. NULL phones drop out on their own: NULL <> '' is not true.
    async with db.execute(
        "SELECT c.chat_id FROM chats c "
        "JOIN contacts lid ON lid.jid_key = "
        "  substr(c.chat_id, 1, instr(c.chat_id, '@') - 1) "
        "JOIN contacts me ON me.jid_key = ? AND me.phone <> '' "
        "WHERE c.chat_id LIKE '%@lid.status' AND lid.phone = me.phone",
        (phone_key,)) as cur:
        ids += [r[0] async for r in cur]
    return ids


@app.get("/api/chats/{chat_id}/messages", response_model=ChatMessages,
         dependencies=_AUTH_DEPS)
async def chat_messages(
    chat_id: str,
    limit: int = Query(500, le=2000),
    offset: int = Query(0, ge=0),
    at: int | None = Query(
        None, description="centre the window on this msg_id (overrides offset)"),
    include_status: bool = Query(
        False, description="interleave the contact's WhatsApp status updates"),
    include_archived: bool = Query(
        False, description="show the full history of a resurfaced archived chat"),
    db: aiosqlite.Connection = Depends(reader),
) -> ChatMessages:
    """One chat as a conversation: The drill-down for EVERY chat, threaded or
    not. Returns the most recent `limit` visible messages (newest page first via
    offset), re-ordered chronologically for display. `n_msgs` is the visible
    count in the returned scope. `offset` counts back from the newest message, so
    the client walks into history by asking for offset + limit, and back towards
    the present with offset - limit. `at` centres the window on one message
    instead: A deep link to something 3000 messages back needs the page that
    holds it, and only the server knows how far back that is. With
    `include_status`, a 1:1 chat also
    interleaves the contact's status updates from its sibling status pseudo-chats
    (each flagged `is_status`): See _status_sibling_ids.

    `threads` carries a card for every thread the returned messages belong to, so
    the feed can name the conversation each message is part of and drill into it.
    The client collapses a thread into its card once the thread is big enough to
    be worth one (MIN_THREAD_CARD), leaving the shorter ones as loose messages,
    which is why both are returned together. The cards are counted under the same
    lens as the messages (_thread_card_select), so a card can't stand in front of
    3 messages while claiming 6.

    Mute: A muted thread is gone from here entirely, messages included, under
    every lens. It is the only triage state keyed by thread rather than by
    message, so it is the only one not already carried by _MSG_HIDDEN.

    Archive: If the chat was archived and has since resurfaced (a newer message
    lifted it back), only messages *after* the archive watermark are returned by
    default (so you catch up on what's new, not re-read everything).
    `archived_cutoff_ts` carries the watermark and `n_done` how many messages are
    being withheld, so the client can offer "Show archived" (include_archived=1)
    to reveal the full history."""
    async with db.execute(
        f"SELECT {_chat_name_sql('chats')} AS name, in_scope, n_members, "
        f"n_participants, {_pinned_sql('chats')} AS pinned "
        "FROM chats WHERE chat_id = ?", (chat_id,)) as cur:
        head = await cur.fetchone()
    if head is None:
        raise HTTPException(404, "chat not found")

    ids = [chat_id]
    if include_status and chat_id.endswith("@s.whatsapp.net"):
        ids += await _status_sibling_ids(db, chat_id)
    placeholders = ",".join("?" * len(ids))

    # Muted threads leave the feed whole: Card and messages alike. In `scope`
    # rather than in `where` so every number built off it agrees (total, n_done,
    # the `at` offset) and the Archived lens doesn't reveal them either, matching
    # what mute means everywhere else (_listed_sql).
    scope = f"m.chat_id IN ({placeholders}) AND NOT {_msg_thread_muted()}"
    where_params = list(ids)

    # A resurfaced chat opens on what you haven't seen: The unmarked messages. The
    # cutoff is the newest message the archive DID cover, which the client renders
    # as the "earlier messages archived" divider. Exact now that marks are per
    # message: Under the old watermark this was a ts comparison that could hide
    # messages the archive never covered.
    state = await _scope_state(scope, tuple(ids))
    cutoff = state.cutoff
    hiding = cutoff is not None and not include_archived
    where = f"{scope} AND NOT {_MSG_HIDDEN}" if hiding else scope

    # Naming ONE message by id outranks the lens, for that message only. The lens
    # answers "what is still open in this chat". `at` answers "show me this", and
    # a bookmark or an interest hit on something since marked done is exactly the
    # case where the two disagree. Without the exemption the window is built
    # around a message the window then filters out, and you land at the newest
    # end with nothing highlighted, which reads as a broken link.
    # Still inside `scope`, so a done message in a MUTED thread stays gone and an
    # id from another chat can't be fished out through this.
    if hiding and at is not None:
        where = f"({scope}) AND (NOT {_MSG_HIDDEN} OR m.msg_id = ?)"
        where_params = [*ids, at]

    # `at`: Put the window around one message rather than at the newest end.
    # Its offset is simply how many visible messages are newer than it, minus
    # half a page so it lands mid-screen with context on both sides. A msg_id
    # that isn't in this chat at all counts 0 newer and falls back to the newest
    # page, which is what the caller saw before.
    if at is not None:
        async with db.execute(
            f"SELECT COUNT(*) FROM messages m WHERE {where} AND {_VISIBLE_MSG} "
            "AND (m.ts, m.msg_id) > (SELECT a.ts, a.msg_id FROM messages a "
            "                        WHERE a.msg_id = ?)",
            (*where_params, at)) as cur:
            offset = max(0, (await cur.fetchone())[0] - limit // 2)

    # Newest-first with LIMIT/OFFSET (so paging walks backward in time), then
    # flip to chronological for rendering.
    sql = _MSG_SELECT.format(where=where) + \
        " ORDER BY m.ts DESC, m.msg_id DESC LIMIT ? OFFSET ?"
    async with db.execute(sql, (*where_params, limit, offset)) as cur:
        rows = list(await cur.fetchall())
    rows.reverse()
    async with db.execute(
        f"SELECT COUNT(*) FROM messages m WHERE {where} AND {_VISIBLE_MSG}",
        tuple(where_params)) as cur:
        total = (await cur.fetchone())[0]

    # How many the lens is holding back right now. Counted over `scope`, not
    # `where`: `where` is the filtered set, so counting the hidden ones inside it
    # is always 0. Zero unless the filter is actually on, so the client can render
    # the pill straight off the number.
    n_done = 0
    if hiding:
        async with db.execute(
            f"SELECT COUNT(*) FROM messages m "
            f"WHERE {scope} AND {_VISIBLE_MSG} AND {_MSG_HIDDEN}",
            tuple(ids)) as cur:                 # `scope`'s own params, not `where`'s
            n_done = (await cur.fetchone())[0]

    # Where the "N new" divider goes: The oldest message WhatsApp still counts as
    # unread. Only meaningful if it is IN the returned window, which the client
    # decides: It draws the divider above that id or not at all.
    async with db.execute(
        f"SELECT m.msg_id FROM messages m "
        f"WHERE {where} AND {_VISIBLE_MSG} AND m.wa_unread = 1 "
        f"ORDER BY m.ts, m.msg_id LIMIT 1", tuple(where_params)) as cur:
        r = await cur.fetchone()
        first_unread = r[0] if r else None

    # Cards for the threads the returned messages sit in. Scoped to those ids, not
    # to the chat: The feed only ever renders a card it has a message for, and a
    # busy chat has thousands of threads it would otherwise ship on every open.
    thread_ids = sorted({r["thread_id"] for r in rows if r["thread_id"] is not None})
    threads = []
    if thread_ids:
        async with db.execute(
            f"{_thread_card_select(hiding)} WHERE t.thread_id IN "
            f"({','.join('?' * len(thread_ids))})", tuple(thread_ids)) as cur:
            threads = [_thread_card(r) for r in await cur.fetchall()]

    # How many conversations are still open in this chat. The WHOLE chat's, not
    # this window's: `threads` above only covers the messages that were loaded,
    # and the header is describing the chat. Same predicate as every other thread
    # count (_listed_sql), so the number can't contradict the list behind it.
    n_threads = 0
    if head["in_scope"]:
        async with db.execute(
            f"SELECT COUNT(*) FROM threads t "
            f"WHERE t.chat_id = ? AND {_listed_sql('t')}", (chat_id,)) as cur:
            n_threads = (await cur.fetchone())[0]

    media_cutoff = int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400
    return ChatMessages(
        chat_id=chat_id, chat_name=head["name"], n_msgs=total,
        n_members=head["n_members"], n_participants=head["n_participants"],
        threaded=bool(head["in_scope"]), archived_cutoff_ts=cutoff,
        n_done=n_done, n_threads=n_threads, first_unread_id=first_unread,
        has_open=state.has_open, offset=offset, pinned=bool(head["pinned"]),
        messages=[_message_out(r, media_cutoff) for r in rows],
        threads=threads,
    )


@app.get("/api/threads/{thread_id}", response_model=ThreadDetail, dependencies=_AUTH_DEPS)
async def thread_detail(
    thread_id: int,
    include_archived: bool = Query(
        False, description="show the full history of a resurfaced archived thread"),
    at: Optional[int] = Query(
        None, description="msg_id to show even if the lens would hide it"),
    db: aiosqlite.Connection = Depends(reader),
) -> ThreadDetail:
    async with db.execute(
        f"""SELECT t.thread_id, t.chat_id, {_chat_name_sql()} AS chat_name,
                  t.label, t.summary, t.summary_long, t.stable_key,
                  CAST(t.last_active_ts AS INTEGER) AS last_active_ts,
                  CAST(t.start_ts AS INTEGER) AS start_ts,
                  CAST(t.end_ts AS INTEGER) AS end_ts, {_THREAD_VISIBLE} AS n_msgs,
                  {_archived_sql()} AS archived, {_muted_sql()} AS muted
           FROM threads t JOIN chats c ON c.chat_id = t.chat_id
           WHERE t.thread_id = ?""", (thread_id,)) as cur:
        head = await cur.fetchone()
    if head is None:
        raise HTTPException(404, "thread not found")

    # A resurfaced thread opens on what you haven't seen: See chat_messages.
    cutoff = (await _scope_state("m.thread_id = ?", (thread_id,))).cutoff

    where = "m.thread_id = ?"
    where_params = [thread_id]
    if cutoff is not None and not include_archived:
        # `at` outranks the lens for that one message: See chat_messages. A
        # thread renders whole, so there is no window to place, only this.
        if at is not None:
            where += f" AND (NOT {_MSG_HIDDEN} OR m.msg_id = ?)"
            where_params.append(at)
        else:
            where += f" AND NOT {_MSG_HIDDEN}"

    # Chronological: A thread is a conversation, read top to bottom.
    sql = _MSG_SELECT.format(where=where) + " ORDER BY m.ts, m.msg_id"
    async with db.execute(sql, tuple(where_params)) as cur:
        rows = await cur.fetchall()
    # A thread with no visible rows is either an orphan (a message-less row the
    # threading pipeline hasn't swept yet) or holds only value-less system rows,
    # both would render as a blank thread. Treat it as absent rather than serve an
    # empty shell. Matches _listed_sql's visible-count guard.
    if not rows:
        raise HTTPException(404, "thread not found")
    # Media older than the cutoff is purged from the cache and not served, so the
    # client shows a "removed (too old)" placeholder instead of a broken image.
    # media_pending flags rows that arrived as metadata only (e.g. wa-web sync),
    # bytes come with the next full phone backup. See _message_out.
    media_cutoff = int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400
    messages = [_message_out(r, media_cutoff) for r in rows]
    return ThreadDetail(
        thread_id=head["thread_id"], chat_id=head["chat_id"],
        chat_name=head["chat_name"], label=head["label"], summary=head["summary"],
        summary_long=head["summary_long"],
        start_ts=head["start_ts"], end_ts=head["end_ts"],
        # The rendered (visible) count, matching the messages we return + the cards.
        n_msgs=len(messages),
        archived=bool(head["archived"]), muted=bool(head["muted"]),
        archived_cutoff_ts=cutoff,
        messages=messages,
    )


@app.post("/api/threads/{thread_id}/flag", dependencies=_AUTH_DEPS)
async def flag_thread(request: Request, thread_id: int, body: ThreadFlagIn) -> dict:
    """Record that this thread is disentangled wrong, and why: Two conversations
    in one cut, one conversation split across several, replies attached to the
    wrong parent. Nothing in the app reads these. They are the raw material for
    working on threading (db/schema.sql thread_flags).

    The row keeps the message ids rather than just the thread_id, because the next
    pipeline run re-cuts every thread: A flag that only pointed at the thread
    would, by the time anyone read it, describe a set of messages that no longer
    exists. Flagging twice files two complaints, which is right: They are
    observations, not a state."""
    db = app.state.db
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(400, "reason is required")
    async with db.execute(
        "SELECT chat_id, label, summary FROM threads WHERE thread_id = ?",
        (thread_id,)) as cur:
        t = await cur.fetchone()
    if t is None:
        raise HTTPException(404, "thread not found")
    async with db.execute(
        "SELECT msg_id FROM messages WHERE thread_id = ? ORDER BY ts, msg_id",
        (thread_id,)) as cur:
        msg_ids = [r[0] for r in await cur.fetchall()]
    async with write_tx(app.state) as w:
        await w.execute(
            "INSERT INTO thread_flags (thread_id, chat_id, label, msg_ids, reason) "
            "VALUES (?,?,?,?,?)",
            (thread_id, t["chat_id"], t["label"] or t["summary"],
             json.dumps(msg_ids), reason))
    request.state.action_detail = {"thread_id": thread_id, "n_msgs": len(msg_ids)}
    return {"flagged": True}


_qa_client = None


def _ask_sync(prompt: str) -> str:
    global _qa_client
    if _qa_client is None:
        _qa_client = llm_provider.make_client(THREAD_QA_MODEL)
    return llm_provider.generate_json(
        _qa_client, THREAD_QA_MODEL, prompt, thread_qa.SCHEMA,
        max_output_tokens=2000, temperature=0.0)["answer"]


# A box on a page, not a chat app: Ten earlier questions is more than anyone
# scrolls back through, and it keeps a runaway client from growing the prompt.
_QA_HISTORY = 10
_QA_MAX_CHARS = 2000


@app.post("/api/threads/{thread_id}/ask", response_model=ThreadAnswer,
          dependencies=_AUTH_DEPS)
async def ask_thread(
    thread_id: int, body: ThreadAskIn, db: aiosqlite.Connection = Depends(reader),
) -> ThreadAnswer:
    """Answer a question about this thread from its messages (thread_qa.py)."""
    question = body.question.strip()[:_QA_MAX_CHARS]
    if not question:
        raise HTTPException(400, "question is required")
    async with db.execute(
            f"SELECT {_chat_name_sql()} FROM threads t "
            "JOIN chats c ON c.chat_id = t.chat_id WHERE t.thread_id = ?",
            (thread_id,)) as cur:
        head = await cur.fetchone()
    if head is None:
        raise HTTPException(404, "thread not found")
    # The whole thread, done or not: The question is about the conversation,
    # not about what is still open in it. A voice message reads as its
    # transcript, which is often where the answer is.
    async with db.execute(
            f"""SELECT CAST(m.ts AS INTEGER), m.from_me, {_sender_name_sql()},
                       COALESCE(NULLIF(TRIM(m.text), ''), NULLIF(TRIM(m.caption), ''),
                                '[voice] ' || vt.text)
                FROM messages m {_sender_joins()}
                LEFT JOIN voice_transcripts vt ON vt.msg_id = m.msg_id
                WHERE m.thread_id = ? AND m.is_meta = 0
                ORDER BY m.ts, m.msg_id""", (thread_id,)) as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    history = [(t.question, t.answer) for t in body.history[-_QA_HISTORY:]]
    prompt = thread_qa.prompt(head[0], rows, history, question)

    spent_before = genai_usage.snapshot()
    try:
        answer = await asyncio.wait_for(asyncio.to_thread(_ask_sync, prompt), 60)
    except Exception as e:
        logger.warning("ask: thread %s failed: %s", thread_id, str(e)[:120])
        raise HTTPException(502, "could not get an answer") from e
    finally:
        genai_usage.log_report("thread ask", since=spent_before)
    return ThreadAnswer(answer=answer.strip())


@app.post("/api/feedback", dependencies=_AUTH_DEPS)
async def app_feedback(request: Request, body: AppFeedbackIn) -> dict:
    """File an idea or gripe about the app, from wherever it occurred to me.

    Write-only: Nothing reads these back in the app, deliberately (db/schema.sql
    app_feedback). The screen the note was written on is recorded with it,
    because a one-line "this is cramped" is unactionable without it.

    Sibling of flag_thread above: That one complains about the DATA and keeps the
    messages, this one complains about the SOFTWARE and keeps the route."""
    note = body.note.strip()
    if not note:
        raise HTTPException(400, "note is required")
    async with write_tx(app.state) as db:
        cur = await db.execute(
            "INSERT INTO app_feedback (note, url, view) VALUES (?,?,?)",
            (note, body.url, body.view))
    request.state.action_detail = {"view": body.view}
    return {"id": cur.lastrowid}


# ------------------------------------------------------- archive and snooze --
# The app's main writes, and both are the same operation: Mark every message the
# gesture covers (message_triage), so the thread/chat stops being open. Neither
# is keyed by thread: See the predicates at the top of this file. (Mute, below,
# is the one gesture that has to be, because it covers messages that don't exist
# yet, db/schema.sql thread_mutes says why that is safe where this wasn't.)
#
# Every gesture marks its whole scope, INCLUDING my own messages and the
# invisible system rows. Only the visible incoming ones can hold a scope open, so
# marking the rest changes nothing today. It stops a later reclassification (a
# system row that gains text, a media stub that gains bytes) from resurfacing
# something the user dismissed months ago.

# Message-scope fragments (over alias `m`) the gestures below mark.
_SCOPE_THREAD = "m.thread_id = ?"
_SCOPE_CHAT = "m.chat_id = ?"


# Strong references to the in-flight cleanup fan-outs. asyncio only holds a weak
# one, so a task nobody keeps can be collected mid-await and silently vanish.
_triage_tasks: set[asyncio.Task] = set()


async def _publish_triage(scope: str, params: tuple, handled: bool) -> None:
    """Announce a triage gesture on both roads.

    The SSE bump is worth having on its own, and predates the rest: A second open
    tab sat stale after an archive until something ingested.

    `handled` says the gesture HID something. That is the only direction that can
    clear a notification, so it is the only one that wakes a phone (push_triage).
    Reopening moves the other way and must never draw one."""
    async with app.state.db.execute(
        f"SELECT DISTINCT m.chat_id FROM messages m WHERE {scope}", params) as cur:
        chat_ids = [r[0] for r in await cur.fetchall()]
    if not chat_ids:
        return
    hub = getattr(app.state, "events", None)
    if hub is not None:
        hub.publish({"type": "triage", "chat_ids": chat_ids})
    if handled:
        task = asyncio.create_task(push_triage())
        _triage_tasks.add(task)
        task.add_done_callback(_triage_tasks.discard)


async def _archive_msgs(scope: str, params: tuple, now: int) -> None:
    """Mark every message in `scope` archived, stamped `now`.

    One gesture's messages share one stamp, which is what scopes its Undo. The
    ON CONFLICT guard only stamps messages that carry no archive mark yet, so
    re-archiving a chat leaves the earlier gesture's messages on their earlier
    stamp: Undoing the second archive then reopens only what the second one
    covered. (The watermark model needed a `prev_chat_ts` round-trip through the
    client to approximate this, here it falls out of the data.)"""
    async with write_tx(app.state) as db:
        await db.execute(
            f"""INSERT INTO message_triage (msg_id, archived_at)
                SELECT m.msg_id, ? FROM messages m WHERE {scope}
                ON CONFLICT(msg_id) DO UPDATE SET archived_at = excluded.archived_at
                  WHERE message_triage.archived_at IS NULL""",
            (now, *params))
        # Flag the chats outright instead of relying on the triggers the upsert
        # just fired. Re-archiving an already-archived chat updates NO row, so it
        # fires nothing, which made "archive it again" useless against a chat
        # whose stats had gone stale, the one repair a reader would think to try.
        # Idempotent and over-eager by design: A spurious flag costs one recompute.
        await db.execute(
            f"""INSERT INTO chat_stats_dirty
                SELECT DISTINCT m.chat_id FROM messages m WHERE {scope}
                  AND NOT EXISTS (SELECT 1 FROM chat_stats_dirty d
                                   WHERE d.chat_id = m.chat_id)""",
            params)
        # Publish the recompute in the SAME commit as the marks, so no reader can
        # see one without the other. Flagging alone and leaving the refresh to the
        # next /api/chats is not enough: That reader runs its dirty check and its
        # query as two separate awaits on this shared connection, so an archive
        # committing in between is answered with stats that predate it: A
        # post-archive response saying the chat is still open. React Query caches
        # that for staleTime, which is why the chat came back and stayed back
        # until a hard reload (2026-08-07).
        await _refresh_chat_stats()
    await _publish_triage(scope, params, True)


async def _n_listed(thread_where: str, params: tuple) -> int:
    """How many threads matching `thread_where` (over alias t) are listed right
    now. Read before a bulk gesture so the count in the Undo toast is the count
    the user was looking at."""
    async with app.state.db.execute(
        f"SELECT COUNT(*) FROM threads t "
        f"WHERE {thread_where} AND {_listed_sql()}", params) as cur:
        return (await cur.fetchone())[0]


async def _unarchive_msgs(scope: str, params: tuple, since: int | None) -> int:
    """Clear the archive mark across `scope`. Returns messages reopened. `since`
    (an archive's undo_ts) restricts it to that gesture, leaving earlier archives
    of the same chat intact. Omit it to reopen everything."""
    extra = " AND archived_at >= ?" if since is not None else ""
    tail: tuple = (since,) if since is not None else ()
    async with write_tx(app.state) as db:
        cur = await db.execute(
            f"UPDATE message_triage SET archived_at = NULL WHERE msg_id IN "
            f"(SELECT m.msg_id FROM messages m WHERE {scope}){extra}",
            (*params, *tail))
        n = cur.rowcount
        await db.execute("DELETE FROM message_triage "
                         "WHERE archived_at IS NULL AND snoozed_until IS NULL")
        await _refresh_chat_stats()   # same commit as the marks: See _archive_msgs
    await _publish_triage(scope, params, False)
    return n


async def _thread_scope(thread_id: int) -> None:
    """404 unless the thread exists (so a triage call can't silently no-op)."""
    async with app.state.db.execute(
        "SELECT 1 FROM threads WHERE thread_id = ?", (thread_id,)) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(404, "thread not found")


@app.post("/api/threads/{thread_id}/archive", dependencies=_AUTH_DEPS)
async def archive_thread(thread_id: int) -> dict:
    await _thread_scope(thread_id)
    await _archive_msgs(_SCOPE_THREAD, (thread_id,), int(time.time()))
    return {"archived": True}


@app.delete("/api/threads/{thread_id}/archive", dependencies=_AUTH_DEPS)
async def unarchive_thread(thread_id: int) -> dict:
    await _thread_scope(thread_id)
    await _unarchive_msgs(_SCOPE_THREAD, (thread_id,), None)
    return {"archived": False}


def _scope_msgs(msg_ids: list[int]) -> str:
    """Message-scope fragment for an explicit set of ids. The two scopes above are
    named columns. This one is a list, so it builds its own placeholders."""
    return f"m.msg_id IN ({','.join('?' * len(msg_ids))})"


@app.post("/api/messages/archive", dependencies=_AUTH_DEPS)
async def archive_messages(body: MsgIdsIn) -> dict:
    """Archive an explicit set of messages: The gesture behind `e` on an
    Interests hit card.

    The narrowest scope the triage model has, and the right one here: A hit is a
    message, not a thread. Most interest hits are in chats that never get threaded
    (that reach is the point of Interests), so a thread-scoped archive would have
    left `e` inert on the majority of the feed, which is exactly how it behaved.
    Archiving the whole chat instead would bury months of unrelated conversation
    to dismiss one card."""
    if not body.msg_ids:
        raise HTTPException(400, "no msg_ids")
    now = int(time.time())
    await _archive_msgs(_scope_msgs(body.msg_ids), tuple(body.msg_ids), now)
    return {"archived_count": len(body.msg_ids), "undo_ts": now}


@app.delete("/api/messages/archive", dependencies=_AUTH_DEPS)
async def unarchive_messages(body: MsgIdsIn) -> dict:
    """Undo the above. No `since`: The gesture named its messages, so reopening
    exactly those is already scoped to it."""
    if not body.msg_ids:
        raise HTTPException(400, "no msg_ids")
    n = await _unarchive_msgs(_scope_msgs(body.msg_ids), tuple(body.msg_ids), None)
    return {"restored_count": n}


@app.post("/api/chats/{chat_id}/archive", dependencies=_AUTH_DEPS)
async def archive_chat(request: Request, chat_id: str) -> dict:
    """Archive a whole chat: Every message in it, threaded or not. One statement
    covers both chat shapes, and covers the messages a threaded chat hasn't had
    cut into threads yet."""
    now = int(time.time())
    n = await _n_listed("t.chat_id = ?", (chat_id,))
    await _archive_msgs(_SCOPE_CHAT, (chat_id,), now)
    request.state.action_detail = {"chat_id": chat_id, "threads_archived": n}
    return {"archived_count": n, "undo_ts": now}


@app.delete("/api/chats/{chat_id}/archive", dependencies=_AUTH_DEPS)
async def unarchive_chat(chat_id: str, since: int | None = None) -> dict:
    """Un-archive a whole chat: The reverse of POST .../archive, and its Undo.
    With `since` (the archive's undo_ts) it reopens only what that archive
    covered. Without it, the chat's entire history."""
    n = await _unarchive_msgs(_SCOPE_CHAT, (chat_id,), since)
    return {"restored_count": n}


async def _set_pin(chat_id: str, pinned: bool) -> dict:
    """Record a pin gesture for the bridge to carry to WhatsApp (see
    db/schema.sql chats.pin_wish). The list obeys it at once. A newer gesture
    replaces one still pending, with a fresh retry budget."""
    async with write_tx(app.state) as db:
        cur = await db.execute(
            "UPDATE chats SET pin_wish = ?, pin_wish_at = ?, pin_wish_attempts = 0 "
            "WHERE chat_id = ?", (int(pinned), int(time.time()), chat_id))
    if cur.rowcount == 0:
        raise HTTPException(404, "chat not found")
    return {"pinned": pinned}


@app.post("/api/chats/{chat_id}/pin", dependencies=_AUTH_DEPS)
async def pin_chat(chat_id: str) -> dict:
    """Pin a chat, here and on WhatsApp: It tops the list under every lens."""
    return await _set_pin(chat_id, True)


@app.delete("/api/chats/{chat_id}/pin", dependencies=_AUTH_DEPS)
async def unpin_chat(chat_id: str) -> dict:
    return await _set_pin(chat_id, False)


# -------------------------------------------------------------------- snooze --
# The time-boxed cousin: The same per-message mark, but it expires on its own.
# `until` is the client's next local 06:00, so the wake time honours the user's
# timezone. No sweeper: A lapsed mark simply stops hiding its message.


async def _snooze_msgs(scope: str, params: tuple, until: int) -> int:
    """Snooze every message in `scope` that is still open. Returns how many.
    Already-hidden messages are skipped: An archive outranks a timer, and a
    running snooze is already doing this job.

    No _refresh_chat_stats here, unlike archive: None of the cached columns move
    on a snooze (they count `archived_at IS NULL`, which a snooze row leaves
    true), and the snooze facts themselves are computed live. The flag the
    triggers set is over-eager, not load-bearing."""
    async with write_tx(app.state) as db:
        cur = await db.execute(
            f"""INSERT INTO message_triage (msg_id, snoozed_until)
                SELECT m.msg_id, ? FROM messages m
                WHERE {scope} AND NOT {_MSG_HIDDEN}
                ON CONFLICT(msg_id) DO UPDATE
                  SET snoozed_until = excluded.snoozed_until""",
            (until, *params))
    await _publish_triage(scope, params, True)
    return cur.rowcount


async def _unsnooze_msgs(scope: str, params: tuple) -> int:
    """Wake `scope` now: Clear only the OPEN snooze marks, so a lapsed one keeps
    its wake time and the chat stays sorted at it (see
    chat_stats.woke_at_sql)."""
    async with write_tx(app.state) as db:
        cur = await db.execute(
            f"UPDATE message_triage AS tr SET snoozed_until = NULL "
            f"WHERE {_MARK_SNOOZED} "
            f"AND tr.msg_id IN (SELECT m.msg_id FROM messages m WHERE {scope})",
            params)
        n = cur.rowcount
        await db.execute("DELETE FROM message_triage "
                         "WHERE archived_at IS NULL AND snoozed_until IS NULL")
    await _publish_triage(scope, params, False)
    return n


def _valid_until(until: int) -> int:
    """Reject a non-future or absurd wake time. The client sends the next local
    06:00 (at most ~24h out). Cap generously at 60 days to catch bad input."""
    now = int(time.time())
    if until <= now or until > now + 60 * 86400:
        raise HTTPException(400, "snooze `until` must be a near-future epoch")
    return until


@app.post("/api/threads/{thread_id}/snooze", dependencies=_AUTH_DEPS)
async def snooze_thread(thread_id: int, body: SnoozeIn) -> dict:
    until = _valid_until(body.until)
    await _thread_scope(thread_id)
    await _snooze_msgs(_SCOPE_THREAD, (thread_id,), until)
    return {"snoozed": True, "snooze_until": until}


@app.delete("/api/threads/{thread_id}/snooze", dependencies=_AUTH_DEPS)
async def unsnooze_thread(thread_id: int) -> dict:
    await _thread_scope(thread_id)
    await _unsnooze_msgs(_SCOPE_THREAD, (thread_id,))
    return {"snoozed": False}


@app.post("/api/chats/{chat_id}/snooze", dependencies=_AUTH_DEPS)
async def snooze_chat(chat_id: str, body: SnoozeIn) -> dict:
    """Snooze a whole chat, mirroring archive_chat."""
    until = _valid_until(body.until)
    n = await _n_listed("t.chat_id = ?", (chat_id,))
    await _snooze_msgs(_SCOPE_CHAT, (chat_id,), until)
    return {"snoozed": True, "snooze_until": until, "threads_snoozed": n}


@app.delete("/api/chats/{chat_id}/snooze", dependencies=_AUTH_DEPS)
async def unsnooze_chat(chat_id: str) -> dict:
    """Wake a whole chat, including threads snoozed on their own beforehand,
    what the Snoozed view's single per-chat "wake all" card promises."""
    await _unsnooze_msgs(_SCOPE_CHAT, (chat_id,))
    return {"snoozed": False}


# ---------------------------------------------------------------------- mute --
# The standing hide: Archive and snooze both end when a new message arrives, mute
# doesn't. That is the whole reason it can't be a per-message mark: The messages
# it has to cover haven't been written yet, so it is keyed on the thread's
# stable_key instead. db/schema.sql thread_mutes carries the argument for why
# keying by thread is safe for THIS gesture and was not for archive.
#
# Threads only: Muting a whole chat was considered and dropped (a chat you never
# want to see, you leave). There is no unmute-by-time and no undo toast: Mute is
# meant to be permanent, and the Muted view is where you take it back.


async def _settle_mute(key: str) -> None:
    """Publish the mute's effect on chat_stats in the SAME commit as the mute.
    No commit of its own: The caller's write_tx holds the mute.

    A mute moves feed_ts and open_ts, which is what the chat row dates and
    previews itself by. Same argument as _archive_msgs: Flagging alone and
    leaving the refresh to the next /api/chats loses the race on this shared
    connection. Flagged outright rather than trusting the triggers, because
    re-muting an already-muted thread writes no row and so fires none."""
    await app.state.db.execute(
        """INSERT INTO chat_stats_dirty
           SELECT DISTINCT t.chat_id FROM threads t WHERE t.stable_key = ?
             AND NOT EXISTS (SELECT 1 FROM chat_stats_dirty d
                              WHERE d.chat_id = t.chat_id)""", (key,))
    await _refresh_chat_stats()


async def _thread_stable_key(thread_id: int) -> str:
    """The thread's mute handle, or 404. Mirrors `_thread_scope` for the gestures
    that key on stable_key rather than on the thread's messages."""
    async with app.state.db.execute(
        "SELECT stable_key FROM threads WHERE thread_id = ?", (thread_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, "thread not found")
    if not row[0]:
        # Every thread the pipeline writes has one. A row without it predates the
        # key or was hand-inserted, and there is nothing stable to mute.
        raise HTTPException(409, "thread has no stable key to mute")
    return row[0]


@app.post("/api/threads/{thread_id}/mute", dependencies=_AUTH_DEPS)
async def mute_thread(request: Request, thread_id: int) -> dict:
    """Mute a thread: It leaves every list and stays gone, however many messages
    arrive. Idempotent: Re-muting keeps the original gesture's timestamp, which
    is what the Muted view sorts on."""
    key = await _thread_stable_key(thread_id)
    async with write_tx(app.state) as db:
        await db.execute(
            "INSERT INTO thread_mutes (stable_key, muted_at) VALUES (?, ?) "
            "ON CONFLICT(stable_key) DO NOTHING", (key, int(time.time())))
        await _settle_mute(key)
    request.state.action_detail = {"thread_id": thread_id, "stable_key": key}
    return {"muted": True}


@app.delete("/api/threads/{thread_id}/mute", dependencies=_AUTH_DEPS)
async def unmute_thread(thread_id: int) -> dict:
    """Unmute: The thread returns to its chat's list, subject to the ordinary
    archive/snooze rules it was under before."""
    key = await _thread_stable_key(thread_id)
    async with write_tx(app.state) as db:
        await db.execute("DELETE FROM thread_mutes WHERE stable_key = ?", (key,))
        await _settle_mute(key)
    return {"muted": False}


@app.get("/api/muted", response_model=ThreadPage, dependencies=_AUTH_DEPS)
async def list_muted(
    limit: int = Query(100, le=500),
    offset: int = Query(0, ge=0),
    db: aiosqlite.Connection = Depends(reader),
) -> ThreadPage:
    """The Muted view: Every muted thread, most-recently-muted first.

    Joins FROM thread_mutes so a mute whose thread no longer exists under that
    key simply doesn't appear: The row stays (nothing sweeps it, see
    db/schema.sql) and starts working again if that thread is ever cut the same
    way. The visible-message guard matches _listed_sql: A thread that would open
    blank has no business being listed here either."""
    rows_sql = f"""
        SELECT t.thread_id, t.chat_id, {_chat_name_sql()} AS chat_name,
               t.label, t.summary,
               CAST(t.start_ts AS INTEGER) AS start_ts,
               CAST(t.end_ts AS INTEGER) AS end_ts, {_THREAD_VISIBLE} AS n_msgs,
               {_N_SENDERS} AS n_senders,
               {_THREAD_UNREAD} AS n_unread,
               {_TOP_SENDERS} AS top_senders,
               {_PREVIEW} AS preview,
               {_archived_sql()} AS archived,
               1 AS muted
        FROM thread_mutes tm
        JOIN threads t ON t.stable_key = tm.stable_key
        JOIN chats c ON c.chat_id = t.chat_id
        WHERE {_THREAD_VISIBLE} > 0
        ORDER BY tm.muted_at DESC
        LIMIT ? OFFSET ?
    """
    async with db.execute(rows_sql, (limit, offset)) as cur:
        rows = await cur.fetchall()
    async with db.execute(
        f"SELECT COUNT(*) FROM thread_mutes tm "
        f"JOIN threads t ON t.stable_key = tm.stable_key "
        f"WHERE {_THREAD_VISIBLE} > 0") as cur:
        total = (await cur.fetchone())[0]
    return ThreadPage(threads=[_thread_card(r) for r in rows], total=total)


# ------------------------------------------------------------------ send (outbound) --
# Enqueue a user-composed message/reaction for the bridge to send on the live
# WhatsApp account. This only WRITES a queue row (behind the app's own login): The
# always-on bridge polls it (see api/ingest.py send/pending|ack) and does the actual
# sending, and only when UNTHREAD_BRIDGE_ALLOW_SEND is on. See docs/wa-send.md.

_SEND_MAX_BODY = 4096            # generous text cap. WhatsApp's own limit is ~65k
_QUOTE_PREVIEW_CHARS = 160       # how much of the original to inline on a fallback
# WhatsApp's own edit window. Past it the recipients' clients reject the edit and
# it simply doesn't apply, so refusing here is more honest than queueing a send
# that will silently do nothing. The web app hides the pencil on the same rule
# (web/src/api/client.ts EDIT_WINDOW_S): This is the one that decides.
_EDIT_WINDOW_S = 15 * 60
# Scheduled sends. The lead keeps a send-later from being a send-now with extra
# steps, and gives the cancel margin room. The margin is how close to its time a
# scheduled send can still be taken back: The bridge polls every 2s, and one it
# has already fetched goes out whatever the queue says afterwards.
_SCHEDULE_MIN_LEAD_S = 60
_SCHEDULE_MAX_AHEAD_S = 365 * 86400
_SCHEDULE_CANCEL_MARGIN_S = 30


# How many @-mentions one outbound message may carry. WhatsApp itself is looser,
# but a resolve pass is a query per send and nothing typed by hand goes near this.
_SEND_MENTION_MAX = 32

# What counts as a mention in something I am SENDING. Stricter than _MENTION_RE,
# which reads what WhatsApp already stored: An `@` only opens a mention at the
# start of a word, so "write to sam@41791234567.example" pings nobody. The
# composer applies the same rule (web/src/lib/mentions.ts), and the two have to
# agree, or the box shows one thing and the wire carries another.
_SEND_MENTION_RE = re.compile(r"(?<![^\s])@(\d{5,})")


async def _mention_jids(db, chat_id: str, body: str) -> str | None:
    """The full JIDs behind the `@<digits>` in `body`, as a JSON array, or None.

    WhatsApp wants both halves, and they are not the same string: The bare digits
    stay in the text, which is what a client renders as a name, and the full JIDs
    ride in ContextInfo.MentionedJID, which is what actually pings the person.

    Resolved here rather than in the browser, because the app only ever handles
    bare ids (web/src/lib/contacts.tsx): Whether one is a LID or a phone number
    is a fact about the archive, and this is the last point that still has it.

    Two sources, in order: Whoever has spoken in THIS chat, then the 1:1 chats,
    which is how a contact who has only ever messaged me privately is placed. An
    id neither can place is left out, and the message goes with the digits
    showing: Exactly what it does today."""
    ids = list(dict.fromkeys(_SEND_MENTION_RE.findall(body)))[:_SEND_MENTION_MAX]
    if not ids:
        return None
    qs = ",".join("?" * len(ids))
    bare = "substr(jid, 1, instr(jid, '@') - 1)"
    # MIN(rank) with bare columns beside it: SQLite takes them from the row that
    # produced the minimum, so the chat's own members win over the 1:1 fallback.
    async with db.execute(
        f"""WITH cand(jid, rank) AS (
              SELECT DISTINCT sender_jid, 0 FROM messages
               WHERE chat_id = ? AND sender_jid IS NOT NULL
              UNION ALL
              -- The 1:1 chats, matched on the JID suffix rather than on
              -- chats.chat_type, which also holds the exporter's own 'ios'
              -- label and so cannot say what a chat IS.
              SELECT chat_id, 1 FROM chats
               WHERE chat_id LIKE '%@s.whatsapp.net' OR chat_id LIKE '%@lid'
            )
            SELECT {bare} AS id, jid, MIN(rank) FROM cand
             WHERE instr(jid, '@') > 0 AND {bare} IN ({qs})
             GROUP BY id""",
        (chat_id, *ids)) as cur:
        found = {r["id"]: r["jid"] async for r in cur}
    jids = [found[i] for i in ids if i in found]
    return json.dumps(jids) if jids else None


def _is_emoji_reaction(s: str) -> bool:
    """True if `s` is a valid reaction body: Empty (= clear) or made only of emoji
    and emoji modifiers. WhatsApp's own clients only ever send an emoji here, so we
    reject anything containing a letter or digit: A stray "X" going out as a
    reaction is an odd-client fingerprint. Lenient on which emoji: Any pictograph
    passes (a few rare punctuation-based emoji are the accepted cost of the guard)."""
    if s == "":
        return True
    if len(s) > 16:              # one emoji, even a ZWJ family sequence, is short
        return False
    has_pictograph = False
    for ch in s:
        if unicodedata.category(ch)[0] in ("L", "N"):   # letters/digits → not an emoji
            return False
        cp = ord(ch)
        if (cp >= 0x1F000 or 0x2600 <= cp <= 0x27BF or 0x2B00 <= cp <= 0x2BFF
                or 0x2190 <= cp <= 0x21FF or 0x2300 <= cp <= 0x23FF
                or 0x25A0 <= cp <= 0x25FF):
            has_pictograph = True
    return has_pictograph


class SendRequest(BaseModel):
    action_id: str               # UUID minted by the client (idempotency key)
    kind: str                    # "text" | "reply" | "react" | "edit"
    text: str                    # message body, or the reaction emoji ('' = clear)
    target_msg_id: Optional[int] = None   # reply/react/edit: The message acted on
    send_at: Optional[int] = None         # text/reply: Send at this epoch second


class SendQueued(BaseModel):
    action_id: str
    chat_id: str
    kind: str
    body: str
    status: str
    send_at: Optional[int] = None


async def _queued_send(db, action_id: str) -> Optional[SendQueued]:
    """The send already queued under `action_id`, as /send reported it then."""
    async with db.execute(
        "SELECT action_id, chat_id, kind, body, status, send_at FROM wa_send_queue "
        "WHERE action_id = ?", (action_id,)) as cur:
        row = await cur.fetchone()
    return None if row is None else SendQueued(**dict(row))


@app.post("/api/chats/{chat_id}/send", response_model=SendQueued,
          dependencies=_AUTH_DEPS)
async def enqueue_send(chat_id: str, req: SendRequest) -> SendQueued:
    """Queue an outbound action. `reply`/`react`/`edit` resolve their target message's
    full `stanza_id` + sender here (the client passes only `target_msg_id`). A `react`
    whose target has no recovered stanza_id is rejected (can't address a reaction). A
    `reply` in that case DEGRADES to a plain `text` send with the original quoted
    inline: Matching the app's fallback contract. An `edit` has no such fallback and
    is refused outright: It can only ever mean the one message it addresses.
    Idempotent on `action_id`: A re-post returns the already-queued row without
    enqueuing twice."""
    db = app.state.db
    if req.kind not in ("text", "reply", "react", "edit"):
        raise HTTPException(status_code=422,
                            detail="kind must be text|reply|react|edit")
    if not req.action_id:
        raise HTTPException(status_code=422, detail="action_id required")
    body = (req.text or "")
    if req.kind != "react":
        body = body.strip()
    if req.kind in ("text", "reply", "edit") and not body:
        raise HTTPException(status_code=422, detail="empty message")
    if req.kind == "react":
        if not _is_emoji_reaction(body):
            raise HTTPException(status_code=422, detail="reaction must be an emoji")
        # One spelling on the wire, whatever the client sent. A needless U+FE0F on
        # an emoji that already draws as one (✅ ⭐) is not a sequence the
        # receiving client can match, and it arrives as a missing-glyph box.
        # See emoji_stats.normalize.
        body = emoji_stats.normalize(body)
    if len(body) > _SEND_MAX_BODY:
        raise HTTPException(status_code=422, detail="message too long")
    if req.send_at is not None:
        # Messages only: A reaction or an edit is an answer to something on
        # screen now, and an edit would be past WhatsApp's window by then.
        if req.kind not in ("text", "reply"):
            raise HTTPException(status_code=422,
                                detail="only messages can be scheduled")
        now = int(time.time())
        if req.send_at < now + _SCHEDULE_MIN_LEAD_S:
            raise HTTPException(status_code=422,
                                detail="pick a time at least a minute ahead")
        if req.send_at > now + _SCHEDULE_MAX_AHEAD_S:
            raise HTTPException(status_code=422,
                                detail="pick a time within a year")

    # Idempotency: If this action_id is already queued, return it unchanged.
    if (existing := await _queued_send(db, req.action_id)) is not None:
        return existing

    kind = req.kind
    target_stanza = target_participant = target_body = None
    target_from_me = None
    if kind in ("reply", "react", "edit"):
        if req.target_msg_id is None:
            raise HTTPException(status_code=422, detail="target_msg_id required")
        async with db.execute(
            "SELECT stanza_id, sender_jid, from_me, ts, text, caption, is_media "
            "FROM messages WHERE msg_id = ? AND chat_id = ?",
            (req.target_msg_id, chat_id)) as cur:
            tgt = await cur.fetchone()
        if tgt is None:
            raise HTTPException(status_code=404, detail="target message not found in chat")
        if kind == "edit":
            # Everything an edit needs is a hard requirement, not a preference:
            # WhatsApp only accepts one on your own text message, addressed by its
            # full wire id, inside its window. There is no degraded form.
            if not tgt["from_me"]:
                raise HTTPException(
                    status_code=409, detail="you can only edit your own messages")
            if tgt["is_media"]:
                raise HTTPException(
                    status_code=409, detail="only text messages can be edited")
            if tgt["stanza_id"] is None:
                raise HTTPException(
                    status_code=409,
                    detail="cannot edit: this message has no recovered stanza id")
            if int(time.time()) - int(tgt["ts"]) > _EDIT_WINDOW_S:
                raise HTTPException(
                    status_code=409,
                    detail="too late to edit (WhatsApp allows 15 minutes)")
        target_stanza = tgt["stanza_id"]
        # Author JID = the ContextInfo participant. NULL for 1:1 / from_me, the
        # bridge fills those (chat JID / its own JID) at send time.
        target_participant = tgt["sender_jid"]
        target_from_me = tgt["from_me"]
        target_body = tgt["text"] or tgt["caption"]   # for the quoted preview
        if target_stanza is None:
            # No full id → can't address a reaction. A reply degrades to a quote.
            if kind == "react":
                raise HTTPException(
                    status_code=409,
                    detail="cannot react: this message has no recovered stanza id")
            quoted = (target_body or "").strip()
            prefix = ("> " + quoted[:_QUOTE_PREVIEW_CHARS] + "\n\n") if quoted else ""
            kind, body = "text", prefix + body
            target_participant = target_from_me = target_body = None

    mentions = await _mention_jids(db, chat_id, body)
    async with write_tx(app.state) as w:
        # DO NOTHING: A retry can pass the check above while its first try is
        # still in flight (the client saw an error that the server did not).
        cur = await w.execute(
            """INSERT INTO wa_send_queue
                   (action_id, chat_id, kind, body, target_stanza_id,
                    target_participant, target_from_me, target_body, mentions,
                    send_at, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
               ON CONFLICT(action_id) DO NOTHING""",
            (req.action_id, chat_id, kind, body, target_stanza,
             target_participant, target_from_me, target_body, mentions,
             req.send_at))
        inserted = cur.rowcount == 1
        # Rank what I just reacted with, in the same transaction as the send that
        # used it, so the picker offers it straight away instead of at the next
        # migrate. Reactions only: The picker predicts reactions, and emoji typed
        # into a message are a different habit (emoji_stats). Both counts,
        # because a reaction I send is also a reaction in the archive.
        if kind == "react" and inserted:
            for emoji, n in emoji_stats.counts(body).items():
                await w.execute(emoji_stats.BUMP_SQL,
                                (emoji, n, n, float(n), float(n)))
    if not inserted:
        return await _queued_send(db, req.action_id)
    return SendQueued(action_id=req.action_id, chat_id=chat_id, kind=kind,
                      body=body, status="pending", send_at=req.send_at)


class ScheduledSend(BaseModel):
    action_id: str
    body: str
    send_at: int
    # "scheduled" (can still be cancelled), "sending" (its time has come), or
    # "missed" (the bridge was down until too late, so it never went out).
    state: str


class ScheduledPage(BaseModel):
    sends: list[ScheduledSend] = []


def _schedule_state(send_at: int, now: int) -> str:
    if send_at > now + _SCHEDULE_CANCEL_MARGIN_S:
        return "scheduled"
    return "missed" if send_at < now - SEND_STALE_AFTER_S else "sending"


@app.get("/api/chats/{chat_id}/scheduled", response_model=ScheduledPage,
         dependencies=_AUTH_DEPS)
async def scheduled_sends(chat_id: str) -> ScheduledPage:
    """The chat's scheduled messages that have not gone out yet, soonest first.
    A missed one stays here until it is cancelled, so it can't vanish unseen."""
    now = int(time.time())
    async with app.state.db.execute(
        "SELECT action_id, body, send_at FROM wa_send_queue "
        "WHERE chat_id = ? AND status = 'pending' AND send_at IS NOT NULL "
        "ORDER BY send_at, action_id", (chat_id,)) as cur:
        rows = await cur.fetchall()
    return ScheduledPage(sends=[
        ScheduledSend(action_id=r["action_id"], body=r["body"],
                      send_at=r["send_at"],
                      state=_schedule_state(r["send_at"], now))
        for r in rows])


@app.delete("/api/chats/{chat_id}/scheduled/{action_id}", dependencies=_AUTH_DEPS)
async def cancel_scheduled(chat_id: str, action_id: str) -> dict:
    """Take back a scheduled message, or clear a missed one. 409 once it is
    being sent: The bridge may already hold it."""
    now = int(time.time())
    async with write_tx(app.state) as w:
        async with w.execute(
            "SELECT send_at FROM wa_send_queue WHERE action_id = ? AND chat_id = ? "
            "AND status = 'pending' AND send_at IS NOT NULL",
            (action_id, chat_id)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="no such scheduled message")
        if _schedule_state(row["send_at"], now) == "sending":
            raise HTTPException(status_code=409,
                                detail="too late to cancel, it is being sent")
        await w.execute(
            "UPDATE wa_send_queue SET status = 'cancelled', "
            "updated_at = strftime('%s','now') WHERE action_id = ?", (action_id,))
    return {"cancelled": True}


class HeldSend(BaseModel):
    action_id: str
    chat_id: str
    chat_name: Optional[str] = None
    kind: str
    body: str
    due_at: int        # when it was queued, or its scheduled time


class HeldPage(BaseModel):
    sends: list[HeldSend] = []


# A pending send past SEND_STALE_AFTER_S. The bridge no longer gets it, so it
# waits for the user to send or cancel it.
_HELD_SQL = ("q.status = 'pending' AND q.attempts < ? "
             "AND COALESCE(q.send_at, q.created_at) < ?")


def _held_args(now: int) -> tuple:
    return (WA_SEND_MAX_ATTEMPTS, now - SEND_STALE_AFTER_S)


@app.get("/api/sends/held", response_model=HeldPage, dependencies=_AUTH_DEPS)
async def held_sends() -> HeldPage:
    """Sends that could not go out within SEND_STALE_AFTER_S, oldest first."""
    async with app.state.db.execute(
        "SELECT q.action_id, q.chat_id, c.name AS chat_name, q.kind, q.body, "
        "COALESCE(q.send_at, q.created_at) AS due_at FROM wa_send_queue q "
        f"LEFT JOIN chats c ON c.chat_id = q.chat_id WHERE {_HELD_SQL} "
        "ORDER BY due_at, q.action_id", _held_args(int(time.time()))) as cur:
        rows = await cur.fetchall()
    return HeldPage(sends=[HeldSend(**dict(r)) for r in rows])


async def _require_held(w, action_id: str, now: int) -> None:
    async with w.execute(
        f"SELECT 1 FROM wa_send_queue q WHERE q.action_id = ? AND {_HELD_SQL}",
        (action_id, *_held_args(now))) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="no such held message")


@app.post("/api/sends/held/{action_id}/send", dependencies=_AUTH_DEPS)
async def send_held(action_id: str) -> dict:
    """Send a held message after all: It is due again from now."""
    now = int(time.time())
    async with write_tx(app.state) as w:
        await _require_held(w, action_id, now)
        # Both CASEs read the old send_at, so a plain send stays unscheduled.
        await w.execute(
            "UPDATE wa_send_queue SET "
            "send_at = CASE WHEN send_at IS NULL THEN NULL ELSE ? END, "
            "created_at = CASE WHEN send_at IS NULL THEN ? ELSE created_at END, "
            "updated_at = ? WHERE action_id = ?", (now, now, now, action_id))
    return {"queued": True}


@app.delete("/api/sends/held/{action_id}", dependencies=_AUTH_DEPS)
async def cancel_held(action_id: str) -> dict:
    now = int(time.time())
    async with write_tx(app.state) as w:
        await _require_held(w, action_id, now)
        await w.execute(
            "UPDATE wa_send_queue SET status = 'cancelled', updated_at = ? "
            "WHERE action_id = ?", (now, action_id))
        await drop_outbox_file(w, action_id)
    return {"cancelled": True}


# Below the /api/sends/held routes: Declared first, it would shadow them.
@app.get("/api/sends/{action_id}", dependencies=_AUTH_DEPS)
async def send_status(action_id: str) -> dict:
    """A queued action's status: pending, sent, gave_up or cancelled."""
    async with app.state.db.execute(
        "SELECT status FROM wa_send_queue WHERE action_id = ?", (action_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such send")
    return {"status": row["status"]}


# Outbound images (paste-to-send). The bytes never enter the archive DB: They are
# parked in SEND_OUTBOX_DIR under the action_id, fetched once by the bridge, and
# deleted on the ack. What lands in `messages` is the copy that comes back through
# the ordinary media-ingest path after the send, so a picture you sent is stored
# and served exactly like one you received. See send_outbox.py.


@app.post("/api/chats/{chat_id}/send-media", response_model=SendQueued,
          dependencies=_AUTH_DEPS)
async def enqueue_send_media(
    chat_id: str,
    action_id: str = Form(...),
    caption: str = Form(""),
    target_msg_id: Optional[int] = Form(None),
    file: UploadFile = File(...),
) -> SendQueued:
    """Queue an image for the bridge to send, with the composer's text as its
    caption. Multipart rather than JSON so the bytes are not base64 in a request
    body. Everything else matches /send, action_id idempotency included.

    A reply target is honoured only when it has a recovered `stanza_id`. /send's
    fallback for a missing one is to inline the quote as text, and an image has no
    text to prepend it to, so the quote is dropped and the picture still goes,
    rather than the send being refused over its decoration."""
    db = app.state.db
    mime = (file.content_type or "").split(";")[0].strip().lower()
    if mime not in send_outbox.IMAGE_MIMES:
        raise HTTPException(status_code=415, detail=f"can't send {mime or 'that'}")
    # Multipart normalises every newline in a text field to CRLF (the HTML
    # form-data encoding algorithm), so a two-line caption arrives with \r\n
    # where the composer holds \n. /send is JSON and has no such step, which is
    # why only pictures were affected. Undo it here: The \r is our transport's,
    # not something that was typed, and leaving it in makes the caption that
    # comes back from WhatsApp differ from the optimistic bubble's text, so the
    # bubble never matches its own row and the picture shows twice for two
    # minutes (`fulfils` in web/src/lib/useSend.ts).
    body = (caption or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(body) > _SEND_MAX_BODY:
        raise HTTPException(status_code=422, detail="caption too long")

    if (existing := await _queued_send(db, action_id)) is not None:
        return existing

    target_stanza = target_participant = None
    target_from_me = None
    if target_msg_id is not None:
        async with db.execute(
            "SELECT stanza_id, sender_jid, from_me FROM messages "
            "WHERE msg_id = ? AND chat_id = ?", (target_msg_id, chat_id)) as cur:
            tgt = await cur.fetchone()
        if tgt is None:
            raise HTTPException(status_code=404, detail="target message not found in chat")
        if tgt["stanza_id"] is not None:
            target_stanza = tgt["stanza_id"]
            target_participant = tgt["sender_jid"]
            target_from_me = tgt["from_me"]

    # Streamed to disk with a hard cap rather than read(): An upload declaring a
    # small size and then sending gigabytes is the one thing a size check on the
    # header can't stop.
    SEND_OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    dst = send_outbox.outbox_path(action_id, mime)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    size = 0
    try:
        with tmp.open("wb") as fh:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > SEND_IMAGE_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"image over {SEND_IMAGE_MAX_BYTES // (1024 * 1024)} MB")
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="empty image")
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    try:
        mentions = await _mention_jids(db, chat_id, body)
        async with write_tx(app.state) as w:
            # DO NOTHING: The first try of a retry may have landed meanwhile.
            cur = await w.execute(
                """INSERT INTO wa_send_queue
                       (action_id, chat_id, kind, body, target_stanza_id,
                        target_participant, target_from_me, media_path,
                        media_mime, mentions, status)
                   VALUES (?, ?, 'image', ?, ?, ?, ?, ?, ?, ?, 'pending')
                   ON CONFLICT(action_id) DO NOTHING""",
                (action_id, chat_id, body, target_stanza, target_participant,
                 target_from_me, dst.name, mime, mentions))
            inserted = cur.rowcount == 1
            if not inserted:
                async with w.execute(
                    "SELECT status, media_path FROM wa_send_queue "
                    "WHERE action_id = ?", (action_id,)) as c:
                    first = await c.fetchone()
    except BaseException:
        dst.unlink(missing_ok=True)   # no row to drain it → nothing would ever clean up
        raise
    if not inserted:
        # The same name as the first try's file, so the bridge still reads
        # it while that row waits. Once sent, the ack has deleted the first
        # copy and this one would sit in the outbox for good.
        if first["status"] != "pending" or first["media_path"] != dst.name:
            dst.unlink(missing_ok=True)
        return await _queued_send(db, action_id)
    return SendQueued(action_id=action_id, chat_id=chat_id, kind="image",
                      body=body, status="pending")


@app.get("/api/snoozed", response_model=SnoozedPage, dependencies=_AUTH_DEPS)
async def list_snoozed(db: aiosqlite.Connection = Depends(reader)) -> SnoozedPage:
    """Everything currently snoozed, soonest-to-wake first: Individual threads and
    whole un-threaded chats. (A snoozed threaded chat is represented by its threads
    here, so the chat list is restricted to un-threaded chats to avoid double
    listing.)"""
    now = "strftime('%s','now')"

    # Snoozed threads: The same card columns as the chat thread list.
    thread_wake = _snooze_until_sql("thread_id", "t")
    threads_sql = f"""
        SELECT t.thread_id, t.chat_id, {_chat_name_sql()} AS chat_name,
               t.label, t.summary,
               CAST(t.start_ts AS INTEGER) AS start_ts,
               CAST(t.end_ts AS INTEGER) AS end_ts, {_THREAD_VISIBLE} AS n_msgs,
               {_N_SENDERS} AS n_senders,
               {_THREAD_UNREAD} AS n_unread,
               {_TOP_SENDERS} AS top_senders,
               {_PREVIEW} AS preview,
               {_archived_sql()} AS archived,
               {thread_wake} AS snooze_until
        FROM threads t
        JOIN chats c ON c.chat_id = t.chat_id
        WHERE {_thread_snoozed_sql('t')}
        ORDER BY snooze_until ASC, t.end_ts DESC
    """
    async with db.execute(threads_sql) as cur:
        threads = [_thread_card(r) for r in await cur.fetchall()]

    # Snoozed un-threaded chats.
    unread_expr = ("(SELECT COUNT(*) FROM messages m "
                   "WHERE m.chat_id = c.chat_id AND m.wa_unread = 1)")
    await _settle_chat_stats()
    chats_sql = f"""
        {_CS_WITH}
        SELECT c.chat_id, {_chat_name_sql()} AS name, c.n_participants,
               c.n_members, c.in_scope AS threaded, 0 AS n_threads,
               {unread_expr} AS n_unread,
               cs.n_vis AS n_msgs,
               cs.last_ts AS last_ts,
               0 AS archived, 1 AS snoozed,
               {chat_stats.wake_at_sql()} AS snooze_until
        FROM chats c {_CS_JOIN}
        WHERE COALESCE(c.in_scope, 0) = 0 AND {chat_stats.snoozed_sql()}
        ORDER BY snooze_until ASC, last_ts DESC
    """
    async with db.execute(chats_sql) as cur:
        chats = [ChatCard(**dict(r)) for r in await cur.fetchall()]

    return SnoozedPage(chats=chats, threads=threads)


# ---------------------------------------------------------------------- saved --
# Message bookmarks: An explicit collection surfaced in the "Saved" view. An
# idempotent set (the client owns the desired state), keyed by msg_id.

@app.get("/api/saved", response_model=SavedPage, dependencies=_AUTH_DEPS)
async def list_saved(
    limit: int = Query(500, le=2000),
    offset: int = Query(0, ge=0),
    db: aiosqlite.Connection = Depends(reader),
) -> SavedPage:
    """The saved messages, newest-saved first."""
    sql = _MSG_SELECT.format(where="sv.msg_id IS NOT NULL") + \
        " ORDER BY sv.saved_at DESC, m.msg_id DESC LIMIT ? OFFSET ?"
    async with db.execute(sql, (limit, offset)) as cur:
        rows = list(await cur.fetchall())
    async with db.execute("SELECT COUNT(*) FROM saved_messages") as cur:
        total = (await cur.fetchone())[0]
    media_cutoff = int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400
    return SavedPage(
        messages=[_message_out(r, media_cutoff) for r in rows], total=total)


@app.post("/api/messages/{msg_id}/save", response_model=SaveOut,
          dependencies=_AUTH_DEPS)
async def set_saved(msg_id: int, body: SaveIn) -> SaveOut:
    """Save or un-save a message (idempotent). 404 if the message is unknown, so
    a bookmark never dangles on a non-existent msg_id."""
    db = app.state.db
    async with db.execute(
        "SELECT 1 FROM messages WHERE msg_id = ?", (msg_id,)) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(404, "message not found")
    async with write_tx(app.state) as w:
        if body.saved:
            await w.execute(
                "INSERT INTO saved_messages (msg_id, saved_at) "
                "VALUES (?, strftime('%s','now')) "
                "ON CONFLICT(msg_id) DO UPDATE SET saved_at = excluded.saved_at",
                (msg_id,))
        else:
            await w.execute("DELETE FROM saved_messages WHERE msg_id = ?",
                            (msg_id,))
    return SaveOut(msg_id=msg_id, saved=body.saved)


# -------------------------------------------------------------------- search --

def _like_contains(q: str) -> str:
    """`q` as a LIKE pattern matching it anywhere, with LIKE's own wildcards
    escaped so a query containing % or _ searches for those characters."""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


@app.get("/api/search/people", response_model=PersonHitPage, dependencies=_AUTH_DEPS)
async def search_people(
    q: str = Query(..., min_length=1, description="a person's name"),
    limit: int = Query(40, le=200),
    db: aiosqlite.Connection = Depends(reader),
) -> PersonHitPage:
    """Groups you have in common with whoever the query names: The third kind of
    match in the list pane, beside the chats a name titles and the messages a word
    appears in (the design port, stage 6).

    "In common" is participation: WhatsApp's member roster is never stored (the
    bridge keeps a COUNT, see bridge/group.go), so what this can see is who has
    posted. A silent member is therefore invisible here, and the row says how many
    messages back the claim.

    Matched on the RESOLVED author name, which is what the reader typed: The
    `sender` column holds a display name on backup rows and a bare id on live
    ones, so matching the column alone would find one source and not the other.
    System events are out: Being named in a "left the group" line is not a
    conversation you have together."""
    if not q.strip():
        return PersonHitPage(groups=[])
    like = _like_contains(q.strip())
    who = _sender_name_sql()
    # `m.msg_id` beside MAX(ts) is the newest row of the group: SQLite's
    # documented behaviour for a query with one min/max aggregate.
    rows_sql = f"""
        SELECT m.chat_id, {_chat_name_sql()} AS chat_name, m.msg_id,
               MAX(CAST(m.ts AS INTEGER)) AS ts, COUNT(*) AS n,
               group_concat(DISTINCT {who}) AS people
        FROM messages m
        JOIN chats c ON c.chat_id = m.chat_id
        {_sender_joins()}
        WHERE m.from_me = 0 AND m.is_meta = 0
              AND m.chat_id LIKE '%@g.us'
              AND {who} LIKE ? ESCAPE '\\'
        GROUP BY m.chat_id
        ORDER BY ts DESC
        LIMIT ?
    """
    async with db.execute(rows_sql, (like, limit)) as cur:
        rows = await cur.fetchall()
    return PersonHitPage(groups=[
        PersonHit(
            chat_id=r["chat_id"], chat_name=r["chat_name"], msg_id=r["msg_id"],
            ts=r["ts"], n=r["n"], people=r["people"] or "",
        )
        for r in rows
    ])



# ---------------------------------------------------------------- one search --
# Passages (search.py, built nightly by search_index.py) found two ways at once:
# FTS5 for the words, a vector for the meaning, merged by reciprocal rank. With
# `rerank`, a model then reads the top of the merge and keeps what matches, in
# its order. The app asks twice: The merge answers in well under a second, the
# model a few seconds later, and its answer replaces the first.
#
# The vectors are held in memory as one float16 matrix (~60 MB at 40k passages)
# and scored in float32 blocks, so no block costs more than a few MB to convert.

# Candidates each retriever brings to the merge, and the context a message found
# only by its words, not yet in any indexed passage, is read with.
_SEARCH_POOL = 100
_SEARCH_MEDIA = 10           # voice messages by words, images too. Few weak matches
_SEARCH_LOOSE_S = 3600
_SEARCH_LOOSE_ROWS = 20


async def _chunk_matrix(db):
    """(chunk ids, float16 N x D matrix) of every passage vector, cached in
    app.state and reloaded when the index changes. Versioned by row count and
    latest embedded_at: A re-embedded last passage changes only the second."""
    async with db.execute(
        "SELECT COUNT(*), MAX(embedded_at) FROM search_chunks") as cur:
        row = await cur.fetchone()
    ver = (row[0], row[1])
    cache = getattr(app.state, "chunk_cache", None)
    if cache is not None and cache["ver"] == ver:
        return cache["ids"], cache["mat"]
    ids: list[int] = []
    blobs: list[bytes] = []
    async with db.execute(
        "SELECT chunk_id, vector FROM search_chunks ORDER BY chunk_id") as cur:
        async for r in cur:
            ids.append(r[0])
            blobs.append(r[1])
    mat = np.frombuffer(b"".join(blobs), dtype="<f2").reshape(-1, EMBED_DIM)
    app.state.chunk_cache = {"ver": ver, "ids": ids, "mat": mat}
    return ids, mat


def _cosine(mat: np.ndarray, qv: np.ndarray, block: int = 8192) -> np.ndarray:
    # Rows are unit-normed at write time, so the dot product IS the cosine.
    return np.concatenate([mat[i:i + block].astype("float32") @ qv
                           for i in range(0, len(mat), block)] or [np.zeros(0)])


_embed_client = None  # built once, on the first search
_rerank_client = None


def _embed_query(q: str) -> np.ndarray:
    """Embed one query into a unit vector (sync, run off the event loop)."""
    global _embed_client
    from genai_embed import _embed_batch
    if _embed_client is None:
        from google import genai
        from google.genai import types as _types
        from config import GENAI_TIMEOUT_SEC, api_key
        key = api_key()
        if not key:
            raise RuntimeError("no GEMINI_API_KEY set (check .env)")
        _embed_client = genai.Client(
            api_key=key,
            http_options=_types.HttpOptions(timeout=GENAI_TIMEOUT_SEC * 1000),
        )
    vecs = _embed_batch(_embed_client, [q], RateLimiter(rpm=0), SEARCH_QUERY_TASK)
    v = np.asarray(vecs[0], dtype="float32")
    return v / (np.linalg.norm(v) + 1e-9)


def _rerank_sync(prompt: str):
    global _rerank_client
    if _rerank_client is None:
        _rerank_client = llm_provider.make_client(SEARCH_RERANK_MODEL)
    return llm_provider.generate_json(
        _rerank_client, SEARCH_RERANK_MODEL, prompt, search.RERANK_SCHEMA,
        max_output_tokens=4000, temperature=0.0)


_ROW_SQL = f"""
    SELECT m.msg_id, CAST(m.ts AS INTEGER), m.from_me, {_sender_name_sql()},
           {search.BODY}
    FROM messages m {_sender_joins()} {search.BODY_JOIN}
"""


async def _passage_rows(db, chat_id: str, lo: int, hi: int) -> list:
    async with db.execute(
            _ROW_SQL + "WHERE m.chat_id = ? AND m.is_meta = 0 AND m.ts BETWEEN ? AND ? "
            "ORDER BY m.ts, m.msg_id", (chat_id, lo, hi)) as cur:
        return [tuple(r) for r in await cur.fetchall()]


# A candidate is a passage ("c", chunk_id), or a message newer than the index
# ("m", msg_id) that stands for its own hour.
_Key = tuple[str, int]


async def _ranked(db, q: str) -> tuple[list[_Key], dict[_Key, int]]:
    """Candidates for `q`, words and meaning merged, best first, with the
    message each was found by its words at."""
    match = search.fts_any(q)
    if not match:
        return [], {}

    # Words. FTS alone first, so ORDER BY rank takes FTS5's fast path, then the
    # passage each message lies in. A message newer than the index has none and
    # stands as its own candidate, keyed by its id.
    async with db.execute(
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? "
            "ORDER BY rank LIMIT ?", (match, _SEARCH_POOL * 2)) as cur:
        fts_ids = [r[0] for r in await cur.fetchall()]
    # Voice messages and images rank on their own: BM25 scores of two indexes
    # don't compare.
    async with db.execute(
            "SELECT rowid FROM voice_fts WHERE voice_fts MATCH ? "
            "ORDER BY rank LIMIT ?", (match, _SEARCH_MEDIA)) as cur:
        voice_ids = [r[0] for r in await cur.fetchall()]
    async with db.execute(
            "SELECT rowid FROM image_fts WHERE image_fts MATCH ? "
            "ORDER BY rank LIMIT ?", (match, _SEARCH_MEDIA)) as cur:
        image_ids = [r[0] for r in await cur.fetchall()]
    by_words: list[_Key] = []
    by_voice: list[_Key] = []
    by_image: list[_Key] = []
    best: dict[_Key, int] = {}                 # candidate -> its best msg_id
    found = fts_ids + voice_ids + image_ids
    if found:
        ph = ",".join("?" * len(found))
        async with db.execute(
                f"""SELECT m.msg_id, s.chunk_id FROM messages m
                    LEFT JOIN search_chunks s ON s.chat_id = m.chat_id
                     AND m.ts BETWEEN s.start_ts AND s.end_ts
                    WHERE m.msg_id IN ({ph}) AND m.is_meta = 0""",
                found) as cur:
            chunk_of = {r[0]: r[1] for r in await cur.fetchall()}
        for ids, ranking in ((fts_ids, by_words), (voice_ids, by_voice),
                             (image_ids, by_image)):
            for mid in ids:
                if mid not in chunk_of:
                    continue
                k = ("c", chunk_of[mid]) if chunk_of[mid] is not None else ("m", mid)
                best.setdefault(k, mid)
                if k not in ranking:
                    ranking.append(k)

    # Meaning. A failed embedding call costs the search its vector half, not
    # the whole answer: The words still find what they find.
    by_meaning: list[_Key] = []
    ids, mat = await _chunk_matrix(db)
    if ids:
        try:
            qv = await asyncio.to_thread(_embed_query, q)
            sims = _cosine(mat, qv)
            k = min(_SEARCH_POOL, len(ids))
            top = np.argpartition(-sims, k - 1)[:k]
            by_meaning = [("c", ids[i]) for i in top[np.argsort(-sims[top])]]
        except Exception as e:
            logger.warning("search: query embedding failed: %s", str(e)[:120])

    return search.rrf(by_words[:_SEARCH_POOL], by_voice, by_image, by_meaning), best


async def _candidates(db, keys: list[_Key], best: dict[_Key, int]) -> list:
    """(key, chat_id, rows, anchor index) for each key, in order. A key whose
    rows are gone is dropped."""
    # Each candidate's rows: A passage's own span, or a loose message's hour.
    spans: dict[_Key, tuple[str, int, int]] = {}
    chunk_ids = [k[1] for k in keys if k[0] == "c"]
    if chunk_ids:
        ph = ",".join("?" * len(chunk_ids))
        async with db.execute(
                f"SELECT chunk_id, chat_id, start_ts, end_ts FROM search_chunks "
                f"WHERE chunk_id IN ({ph})", chunk_ids) as cur:
            for r in await cur.fetchall():
                spans[("c", r[0])] = (r[1], r[2], r[3])
    loose = [k[1] for k in keys if k[0] == "m"]
    if loose:
        ph = ",".join("?" * len(loose))
        async with db.execute(
                f"SELECT msg_id, chat_id, CAST(ts AS INTEGER) FROM messages "
                f"WHERE msg_id IN ({ph})", loose) as cur:
            for mid, chat_id, ts in await cur.fetchall():
                spans[("m", mid)] = (chat_id, ts - _SEARCH_LOOSE_S, ts + _SEARCH_LOOSE_S)
    cands = []
    for k in keys:
        if k not in spans:
            continue
        chat_id, lo, hi = spans[k]
        rows = await _passage_rows(db, chat_id, lo, hi)
        if k[0] == "m":
            at = next((i for i, r in enumerate(rows) if r[0] == k[1]), 0)
            half = _SEARCH_LOOSE_ROWS // 2
            rows = rows[max(0, at - half):at + half]
        if not rows:
            continue
        at = next((i for i, r in enumerate(rows) if r[0] == best.get(k)), 0)
        cands.append((k, chat_id, rows, at))
    return cands


async def _chat_names(db, chat_ids) -> dict[str, str | None]:
    chats = sorted(set(chat_ids))
    ph = ",".join("?" * len(chats))
    async with db.execute(
            f"SELECT c.chat_id, {_chat_name_sql('c')} FROM chats c "
            f"WHERE c.chat_id IN ({ph})", chats) as cur:
        return {r[0]: r[1] for r in await cur.fetchall()}


@app.get("/api/search", response_model=SearchPage, dependencies=_AUTH_DEPS)
async def search_messages(
    q: str = Query(..., min_length=1, description="words or a description"),
    rerank: bool = Query(False, description="let a model re-rank and filter"),
    limit: int = Query(30, le=100),
    db: aiosqlite.Connection = Depends(reader),
) -> SearchPage:
    spent_before = genai_usage.snapshot()
    keys, best = await _ranked(db, q)
    keys = keys[:SEARCH_RERANK_N]
    if not keys:
        return SearchPage(hits=[], reranked=False)
    cands = await _candidates(db, keys, best)
    names = await _chat_names(db, (c[1] for c in cands))

    order = [(i, c[3]) for i, c in enumerate(cands)]
    reranked = False
    if rerank:
        prompt = search.rerank_prompt(q, [(names.get(c[1]), c[2]) for c in cands])
        try:
            v = await asyncio.wait_for(asyncio.to_thread(_rerank_sync, prompt), 30)
            order = search.parse_rerank(v, [len(c[2]) for c in cands])
            reranked = True
        except Exception as e:
            logger.warning("search: rerank failed, merged order kept: %s", str(e)[:120])
    genai_usage.log_report("search", since=spent_before)

    hits = []
    for i, at in order:
        _k, chat_id, rows, _best = cands[i]
        lines = [SearchLine(msg_id=r[0], sender=r[3], from_me=bool(r[2]), ts=r[1],
                            body=search.mark(r[4], q))
                 for r in search.window(rows, at) if r[4]]
        hits.append(SearchHit(chat_id=chat_id, chat_name=names.get(chat_id),
                              msg_id=rows[at][0], ts=rows[at][1], lines=lines))
    return SearchPage(hits=hits[:limit], reranked=reranked)


# ------------------------------------------------------------- ask all messages --
# A question about the whole archive (ask.py): Rewrite it into one query per
# corpus language, retrieve each as /api/search does, merge, and answer from the
# top passages in one call. Each stage is timed: The wait is the open problem.

_ASK_PASSAGES = 30
_ask_clients: dict[str, object] = {}


def _ask_client(model: str):
    if model not in _ask_clients:
        _ask_clients[model] = llm_provider.make_client(model)
    return _ask_clients[model]


def _ask_llm_sync(model: str, effort: str, prompt: str, schema: dict,
                  max_output_tokens: int):
    return llm_provider.generate_json(
        _ask_client(model), model, prompt, schema,
        max_output_tokens=max_output_tokens, temperature=0.0,
        effort=effort or None)


def _answer_stream_sync(prompt: str):
    return llm_provider.stream_json(
        _ask_client(ASK_MODEL), ASK_MODEL, prompt, ask.ANSWER_SCHEMA,
        max_output_tokens=4000, effort=ASK_EFFORT or None)


async def _in_thread(pieces, timeout: float) -> AsyncIterator[str]:
    """A blocking iterator's items, read on a worker thread, with one deadline
    for the lot. A timeout leaves the thread to finish on its own, as
    asyncio.wait_for(asyncio.to_thread(...)) does."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    end = object()

    def pump():
        try:
            for piece in pieces:
                loop.call_soon_threadsafe(q.put_nowait, piece)
            loop.call_soon_threadsafe(q.put_nowait, end)
        except Exception as e:
            loop.call_soon_threadsafe(q.put_nowait, e)

    loop.run_in_executor(None, pump)
    deadline = loop.time() + timeout
    while (item := await asyncio.wait_for(
            q.get(), deadline - loop.time())) is not end:
        if isinstance(item, Exception):
            raise item
        yield item


def _rewrite_sync(question: str, history: list[tuple[str, str]]) -> list[str]:
    # Its own sqlite3 connection: corpus_languages is synchronous, and refreshes
    # its counts at most once an hour.
    from languages import corpus_languages
    conn = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_S)
    try:
        langs = corpus_languages(conn)
    finally:
        conn.close()
    v = _ask_llm_sync(ASK_REWRITE_MODEL, ASK_REWRITE_EFFORT,
                      ask.rewrite_prompt(langs, history, question),
                      ask.REWRITE_SCHEMA, 2000)
    return ask.parse_queries(v, question)


async def _ask_events(question: str, history: list[tuple[str, str]],
                      db: aiosqlite.Connection):
    """The steps of one answer as (event, data) pairs: A `stage` as each one
    starts, the answer text in `delta` pieces as the model writes it, then
    `done` with the AskAnswer, or `error`. The streamed text still holds the
    model's own [n] markers: `done` carries them checked and renumbered."""
    spent_before = genai_usage.snapshot()
    queries, cands, ms = [question], [], {}
    t0 = time.perf_counter()

    def lap(stage: str, since: float) -> float:
        now = time.perf_counter()
        ms[stage] = round((now - since) * 1000)
        return now

    try:
        yield "stage", {"stage": "rewrite"}
        try:
            queries = await asyncio.wait_for(
                asyncio.to_thread(_rewrite_sync, question, history), 30)
        except Exception as e:
            logger.warning("ask: rewrite failed, searching the question as is: %s",
                           str(e)[:120])
        t = lap("rewrite", t0)
        yield "stage", {"stage": "retrieve", "queries": queries}

        # One after another, not gathered: The first search after a restart
        # loads the vector matrix, and two at once would load it twice.
        rankings, best = [], {}
        for q in queries:
            keys, found_at = await _ranked(db, q)
            rankings.append(keys)
            for k, mid in found_at.items():
                best.setdefault(k, mid)
        cands = await _candidates(db, search.rrf(*rankings)[:_ASK_PASSAGES], best)
        names = await _chat_names(db, (c[1] for c in cands))
        t = lap("retrieve", t)
        yield "stage", {"stage": "answer", "passages": len(cands)}

        prompt = ask.answer_prompt(
            [(names.get(c[1]), c[2]) for c in cands], history, question)
        raw, shown = "", ""
        try:
            async for piece in _in_thread(_answer_stream_sync(prompt), 60):
                raw += piece
                text = ask.answer_so_far(raw)
                if len(text) > len(shown):
                    # From the answer call's start to the first words shown.
                    ms.setdefault("first_token", round(
                        (time.perf_counter() - t) * 1000))
                    yield "delta", {"text": text[len(shown):]}
                    shown = text
            v = genai_json.loads_lenient(raw)
        except Exception as e:
            logger.warning("ask: answer failed: %s", str(e)[:120] or repr(e))
            yield "error", {"detail": "could not get an answer"}
            return
        lap("answer", t)
    finally:
        lap("total", t0)
        # Warning, as for the slow-request line: Nothing below it reaches the
        # journal, and these timings are what tuning Ask starts from.
        logger.warning("ask: %d queries, %d passages, %s", len(queries), len(cands),
                       ", ".join(f"{stage} {n} ms" for stage, n in ms.items()))
        genai_usage.log_report("ask", since=spent_before)

    text, cited = ask.parse_answer(v, [len(c[2]) for c in cands])
    rows = [cands[p][2][m] for p, m in cited]
    ph = ",".join("?" * len(rows))
    async with db.execute(f"SELECT msg_id, thread_id FROM messages "
                          f"WHERE msg_id IN ({ph})", [r[0] for r in rows]) as cur:
        thread_of = {r[0]: r[1] for r in await cur.fetchall()}
    citations = [
        AskCitation(chat_id=cands[p][1], chat_name=names.get(cands[p][1]),
                    msg_id=r[0],
                    snippet=(r[4] or "").replace("<br>", " ")[:200] or None,
                    thread_id=thread_of.get(r[0]), ts=r[1])
        for (p, _m), r in zip(cited, rows)]
    yield "done", AskAnswer(answer=text, citations=citations, queries=queries,
                            timings_ms=ms).model_dump()


@app.post("/api/ask", dependencies=_AUTH_DEPS)
async def ask_all(
    body: AskIn, db: aiosqlite.Connection = Depends(reader),
) -> StreamingResponse:
    """Answer a question from the passages a search finds in every chat, as
    server-sent events (see _ask_events): The answer shows as it is written."""
    question = body.question.strip()[:_QA_MAX_CHARS]
    if not question:
        raise HTTPException(400, "question is required")
    history = [(t.question, t.answer) for t in body.history[-_QA_HISTORY:]]

    async def stream():
        async for event, data in _ask_events(question, history, db):
            yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    # text/event-stream also keeps gzip off it, as for /api/events.
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------- media --
# Serve a message's attached image/video/file. Prefer the local preview-quality
# cache (cache_media.py -> MEDIA_CACHE_DIR), which is self-contained. Fall back to
# the raw extracted backup tree (MEDIA_ROOT / chats.media_base / messages.media_path)
# for anything not (yet) cached. Keyed by msg_id so the client never sees a
# filesystem path. Every resolved file is confined to its root (defence-in-depth
# even though the paths come from our own DB).

# The bytes come from contacts, so a document can be HTML or SVG with a script
# in it. Only kinds the browser can't run render inline. All else downloads,
# and nosniff + a sandbox CSP keep a lying mime from running as a page.
_MEDIA_HEADERS = {"Content-Security-Policy": "default-src 'none'; sandbox",
                  "X-Content-Type-Options": "nosniff"}


def _media_response(path: Path, mime: Optional[str]) -> FileResponse:
    mime = mime or "application/octet-stream"
    base = mime.split(";")[0].strip().lower()
    # Inline sends only the checked essence: A raw "audio/ogg, text/html" would
    # pass a prefix check and then render as its last type.
    if (re.fullmatch(r"(image|video|audio)/[a-z0-9.+-]+", base)
            and base != "image/svg+xml"):
        return FileResponse(path, media_type=base, headers=_MEDIA_HEADERS)
    return FileResponse(path, media_type=mime, headers={
        **_MEDIA_HEADERS, "Content-Disposition": "attachment"})


@app.get("/api/media/{msg_id}", dependencies=_AUTH_DEPS)
async def media(
    msg_id: int, db: aiosqlite.Connection = Depends(reader),
) -> FileResponse:
    # 0) Age gate: Media older than the cutoff is intentionally not served (it's
    # purged from the cache): 410 Gone, and NO fallback to the full-res backup.
    async with db.execute("SELECT CAST(ts AS INTEGER) AS ts FROM messages WHERE msg_id = ?",
                          (msg_id,)) as cur:
        mrow = await cur.fetchone()
    if mrow is not None and mrow["ts"] < int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400:
        raise HTTPException(410, "media removed (older than the retention window)")

    # 1) Preview cache first: Small, decoupled from the backup tree.
    async with db.execute(
        "SELECT rel_path, mime FROM media_cache WHERE msg_id = ?", (msg_id,)) as cur:
        cached = await cur.fetchone()
    if cached is not None:
        croot = MEDIA_CACHE_DIR.resolve()
        cpath = (croot / cached["rel_path"]).resolve()
        if cpath.is_relative_to(croot) and cpath.is_file():
            return _media_response(cpath, cached["mime"])
        # else: Cache row without a file, fall through to the raw tree.

    # 2) Fall back to the raw extracted media tree.
    async with db.execute(
        """SELECT m.media_path, m.mime, c.media_base
           FROM messages m JOIN chats c ON c.chat_id = m.chat_id
           WHERE m.msg_id = ?""", (msg_id,)) as cur:
        row = await cur.fetchone()
    if row is None or not row["media_path"]:
        raise HTTPException(404, "no media for this message")
    # media_base ends with '/'. media_path is relative to it. Some media_path
    # values are HTML vCard snippets, not files: Those simply won't resolve.
    rel = f"{row['media_base'] or ''}{row['media_path']}"
    root = MEDIA_ROOT.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404, "media file not found")
    return _media_response(path, row["mime"])


# -------------------------------------------------- protocol-bridge pairing --
# The bridge links a WhatsApp device via a QR flow. While unpaired it serves a
# small JSON status on localhost (the current QR as a data: URI, a countdown, and
# the paired/failed state). The SPA's /pair page renders it. We relay ONLY that
# JSON here (rendering the page is the frontend's job) behind the browser login.
# This is a READ-only GET to a localhost-only, capture-only service. The status
# endpoint lives under /api so production Apache forwards it to this backend with
# no extra rule. When the bridge is already linked (capturing) or not running the
# upstream is unreachable, and we report running:false so the page can say so.
_PAIR_STATUS_URL = BRIDGE_PAIR_URL.rstrip("/") + "/status"


@app.get("/api/pair/status", dependencies=_AUTH_DEPS)
async def pair_status() -> dict:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(_PAIR_STATUS_URL)
        r.raise_for_status()
        return {"running": True, **r.json()}
    except httpx.HTTPError:
        return {"running": False}


# What stops when a model's account is empty, in the words the app shows.
_AI_FEATURES = (
    ("Answers about all chats", ASK_MODEL),
    ("Answers about a thread", THREAD_QA_MODEL),
    ("Image descriptions", IMAGE_MODEL),
    ("Interests", INTEREST_MODEL),
    ("Search by meaning", EMBED_MODEL),
    ("Smart ranking of search results", SEARCH_RERANK_MODEL),
    ("Splitting busy days into threads", DISENTANGLE_MODEL),
    ("Summaries", SUMMARY_MODEL),
    ("Voice transcripts", TRANSCRIBE_MODEL),
)


class AiOutage(BaseModel):
    features: list[str]
    provider: str  # "anthropic" | "gemini" | "openai"
    since: int     # unix seconds of the first refused call


def _ai_outages() -> list[AiOutage]:
    """The AI accounts without credits, and the features each one pauses."""
    return [
        AiOutage(
            features=[name for name, model in _AI_FEATURES
                      if llm_provider.provider_of(model) == provider],
            provider=provider,
            since=since,
        )
        for provider, since in sorted(llm_provider.out_of_credits_since.items())
    ]


class BridgeStatus(BaseModel):
    ai_outages: list[AiOutage]  # not in ok
    ok: bool
    reason: Optional[str] = None  # "bridge" | "whatsapp", see bridge_status
    since: Optional[int] = None   # unix seconds of the last sign of life


@app.get("/api/bridge/status", response_model=BridgeStatus, dependencies=_AUTH_DEPS)
async def bridge_status_view() -> BridgeStatus:
    """Whether new WhatsApp messages can arrive and sends can go out. The app
    shows an overlay while not ok, and a notice per AI account without credits."""
    reason, since = bridge_status()
    return BridgeStatus(ai_outages=_ai_outages(), ok=reason is None,
                        reason=reason, since=since)


# Serve the built SPA last so /api/* wins. Only mounted once `npm run build` has
# produced web/dist (skipped in API-only dev where Vite serves the UI).
if _WEB_DIST.exists():
    app.mount("/", StaticFiles(directory=str(_WEB_DIST), html=True), name="web")

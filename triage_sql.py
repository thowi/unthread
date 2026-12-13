"""SQL fragments for the triage model: Shared by the app (server.py) and the
WhatsApp read-state write-back (api/ingest.py).

Archive and snooze are recorded PER MESSAGE, in message_triage: A gesture marks
every message it covers, and a thread/chat is listed while it still holds an
unmarked message. Nothing is keyed by thread, and nothing compares timestamps.
See db/schema.sql message_triage for why (thread identity is derived and re-cut
on every refine, so any thread-keyed marker drifts or is lost). Mute is the one
exception, keyed by thread, and lives here too (`thread_muted`).

They live here rather than in server.py because both callers must answer "is this
chat still open?" the same way: A chat the app has hidden but the write-back
still considers open (or the reverse) would push the wrong read state onto the
live WhatsApp account. The predicates are string builders (there is no ORM here).
Every one is correlated on an outer alias, so callers need no joins.

All fragments over messages use alias `m`, and over marks use alias `tr`.
"""
from __future__ import annotations

BODY = "COALESCE(NULLIF(TRIM(m.text),''), NULLIF(TRIM(m.caption),''))"

# "Visible" = a message the UI actually renders: It has media (bytes or a
# placeholder) or some text/caption, AND is not a system/protocol notification
# (is_meta): A group-rename or "you were added" carries real text but must not
# count as activity (it would drive recency and resurface a chat with nothing to
# read).
#
# The expression itself lives in db/schema.sql as the VIRTUAL generated column
# messages.is_visible, which is what makes it indexable (ix_msg_vis). VIRTUAL, so
# it is still computed at read time and a reclassification takes effect at once.
# doctor.py asserts the column and BODY above still agree, row for row.
#
# `= 1` IS LOAD-BEARING. SQLite only treats an explicit equality as an index
# constraint. With a bare `m.is_visible` the planner ignores ix_msg_vis, falls
# back to a chat_id scan and re-reads the row to evaluate it (876ms vs 18ms).
# Never write the bare form. See docs/query-performance.md.
VISIBLE_MSG = "m.is_visible = 1"

MARK_ARCHIVED = "tr.archived_at IS NOT NULL"
MARK_SNOOZED = "tr.snoozed_until > strftime('%s','now')"


def marked(cond: str) -> str:
    """SQL boolean over alias `m`: Does this message carry a mark matching `cond`?"""
    return (f"EXISTS (SELECT 1 FROM message_triage tr "
            f"WHERE tr.msg_id = m.msg_id AND ({cond}))")


MSG_ARCHIVED = marked(MARK_ARCHIVED)
MSG_SNOOZED = marked(MARK_SNOOZED)
MSG_HIDDEN = marked(f"{MARK_ARCHIVED} OR {MARK_SNOOZED}")


def is_notes_to_self(alias: str) -> str:
    """SQL boolean: Is `<alias>`'s CHAT one where nobody but me has ever spoken?

    Always the chat, so `<alias>` must carry chat_id (messages and threads both
    do). It takes no scope column for that reason: A thread is a slice of a
    conversation, and who is in the conversation is a fact about the chat. Asked
    per thread it answered yes for the first message of every new thread I start,
    which made my own message activity in a group of 32 people (2026-09-20).
    The chat then sat in Open only with nothing to show, while the
    conversation, which asks this at chat scope, bounced straight back out."""
    return (f"NOT EXISTS (SELECT 1 FROM messages m "
            f"WHERE m.chat_id = {alias}.chat_id AND m.from_me = 0 "
            f"AND {VISIBLE_MSG})")


# Which messages count as ACTIVITY for their scope: What can keep it in the list
# or bring it back. Incoming visible messages only: My own replies must not
# resurface what I archived (I wrote them, so I have obviously seen them), and an
# invisible row is nothing to read. The exception is a CHAT where I am the only
# speaker (notes-to-self) which would otherwise never be listed at all. There, my
# own messages are the activity.
#
# Every builder below therefore comes in two halves, incoming-only and all-rows,
# picked by `is_notes_to_self`. Written as two whole subqueries rather than a
# per-message `from_me = 0 OR <notes-to-self>` so that test is evaluated ONCE per
# scope instead of once per message: The difference between a fully-archived chat
# costing one scan and costing one scan per own-message in it.


# Column order in the builders below is for reading, not for speed: SQLite
# reorders these itself. The cost that does matter is short-circuiting: An open
# scope stops at its first unmarked message (sub-millisecond), while a
# fully-archived one has to examine every message in it. That is why ix_msg_vis
# leads with (chat_id, is_visible): The scan a closed scope cannot avoid is at
# least an index scan. See docs/query-performance.md.

def _exists(col: str, alias: str, extra: str, mine: bool) -> str:
    mine_sql = "" if mine else "AND m.from_me = 0 "
    return (f"EXISTS (SELECT 1 FROM messages m WHERE m.{col} = {alias}.{col} "
            f"{mine_sql}AND {extra} AND {VISIBLE_MSG})")


def _count(col: str, alias: str, extra: str, mine: bool) -> str:
    mine_sql = "" if mine else "AND m.from_me = 0 "
    return (f"(SELECT COUNT(*) FROM messages m WHERE m.{col} = {alias}.{col} "
            f"{mine_sql}AND {extra} AND {VISIBLE_MSG})")


def _agg(fn: str, col: str, alias: str, extra: str, mine: bool) -> str:
    mine_sql = "" if mine else "AND m.from_me = 0 "
    return (f"(SELECT {fn}(tr.snoozed_until) FROM messages m "
            f"JOIN message_triage tr ON tr.msg_id = m.msg_id "
            f"WHERE m.{col} = {alias}.{col} {mine_sql}AND {extra} "
            f"AND {VISIBLE_MSG})")


def _over_activity(col: str, alias: str, build) -> str:
    """`build(mine)` for the two halves, switched on whether anyone else speaks."""
    return (f"(CASE WHEN {is_notes_to_self(alias)} "
            f"THEN {build(True)} ELSE {build(False)} END)")


def open_sql(col: str, alias: str, mark: str = MSG_HIDDEN) -> str:
    """SQL boolean: Does scope `<alias>` still hold something you haven't dealt
    with? `col` is the column that defines the scope ('thread_id' or 'chat_id').

    THE predicate: Every list, count and badge is this or its negation. A scope
    is open while one of its activity messages carries no mark, so a message that
    arrives later (or joins by re-threading) surfaces simply by being unmarked,
    and nothing about how threads are cut can change the answer.

    Also false for a scope with nothing to render at all (no visible messages),
    which is what keeps ghost threads off the lists."""
    return _over_activity(
        col, alias, lambda mine: _exists(col, alias, f"NOT {mark}", mine))


def open_count_sql(col: str, alias: str, mark: str = MSG_HIDDEN) -> str:
    """SQL: How many of scope `<alias>`'s activity messages carry no mark, the
    count behind `open_sql`, so it is 0 exactly when that predicate is false.

    Same activity halves, same marks. Note it can't short-circuit the way the
    boolean does: Counting always scans the whole scope, so use it per page row,
    not as a filter."""
    return _over_activity(
        col, alias, lambda mine: _count(col, alias, f"NOT {mark}", mine))


def scope_has_snooze(col: str, alias: str) -> str:
    """SQL boolean: Is any of this scope's activity under an open snooze? Says
    which of the two hides applies, never whether the scope is hidden."""
    return _over_activity(
        col, alias, lambda mine: _exists(col, alias, MSG_SNOOZED, mine))


def snooze_until_sql(col: str, alias: str) -> str:
    """SQL: When this scope wakes, the EARLIEST open snooze on its activity,
    since that mark waking is what puts the scope back in the list. NULL if
    none."""
    return _over_activity(
        col, alias, lambda mine: _agg("MIN", col, alias, MARK_SNOOZED, mine))


def woke_at_sql(col: str, alias: str) -> str:
    """SQL: When this scope last woke from a snooze on its own (window elapsed,
    mark not since archived), or NULL. A chat that rode a snooze to its wake time
    returns to the list sorted at THAT time (like Gmail) instead of sinking back
    to its old last-message slot. Also what arms the write-back's 'unread'."""
    lapsed = ("tr.archived_at IS NULL "
              "AND tr.snoozed_until <= strftime('%s','now')")
    return _over_activity(
        col, alias, lambda mine: _agg("MAX", col, alias, lapsed, mine))


def archived_at_sql(col: str, alias: str) -> str:
    """SQL: The newest archive gesture covering this scope's activity, or NULL.
    Only meaningful once the scope is closed. It identifies WHICH archive did it,
    which is what the write-back keys its fire-once ledger on."""
    def build(mine: bool) -> str:
        mine_sql = "" if mine else "AND m.from_me = 0 "
        return (f"(SELECT MAX(tr.archived_at) FROM messages m "
                f"JOIN message_triage tr ON tr.msg_id = m.msg_id "
                f"WHERE m.{col} = {alias}.{col} {mine_sql}AND {VISIBLE_MSG})")
    return _over_activity(col, alias, build)


# ------------------------------------------------------------------- mute --
# The one triage state keyed by THREAD rather than by message, because mute must
# cover messages that do not exist yet. A per-message mark cannot: A later
# message is simply unmarked, which is exactly how an archive resurfaces.


def thread_muted(alias: str = "t") -> str:
    """SQL boolean: Has the user muted thread `<alias>`?

    Keyed on `stable_key`, and safe to be, because the drift cuts the harmless
    way: A re-cut that mints a new key loses the mute and the thread comes back,
    rather than hiding something unseen. See db/schema.sql thread_mutes for the
    full argument."""
    return (f"EXISTS (SELECT 1 FROM thread_mutes tm "
            f"WHERE tm.stable_key = {alias}.stable_key)")


def msg_thread_muted(alias: str = "m") -> str:
    """SQL boolean: Is message `<alias>`'s thread muted? `thread_muted` reached
    from the message side, for the callers that start from messages rather than
    threads: The conversation feed, and chat_stats' own recompute. Without it a
    mute drops the thread from every count and from the Muted view while its card
    sits on in the chat it was muted in, which is where the gesture is made.

    The NULL test is redundant (a NULL thread_id joins to nothing) and paid for
    anyway: An un-threaded chat cannot hold a muted message, and skipping the
    subquery there is what keeps chat_stats' scan of the 139k-message 1:1 at
    101ms instead of 137ms. `thread_id` is the last column of ix_msg_vis so that
    scan can read it without leaving the index."""
    return (f"({alias}.thread_id IS NOT NULL AND "
            f"EXISTS (SELECT 1 FROM threads t_mu JOIN thread_mutes tm "
            f"ON tm.stable_key = t_mu.stable_key "
            f"WHERE t_mu.thread_id = {alias}.thread_id))")

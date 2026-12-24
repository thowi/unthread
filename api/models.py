"""Pydantic response models for the unthread API."""
from __future__ import annotations

from pydantic import BaseModel


class Stats(BaseModel):
    messages: int
    chats: int
    thread_embeddings: int
    topics: int                # clusters, no page any more, but they still feed
                               # the interest suggestions, so ops can see them
    threads: int
    in_scope_chats: int


class Counts(BaseModel):
    """Badge counts for the view switcher: How many items each view holds now."""
    chats: int                # chats in the default list (not archived/snoozed)
    interests: int = 0        # interests with at least one un-hidden hit (NOT a
                              # hit count: "3 interests have something" is
                              # actionable, "1209" is not)
    saved: int                # saved messages
    snoozed: int              # snoozed items (threads + un-threaded chats)
    muted: int = 0            # muted threads (menu entry, not a switcher tab)


class ReactionActor(BaseModel):
    """One person behind a reaction pill.

    `id` is the bare LID or phone (contacts.jid_key), for the client to resolve
    to a name the way it resolves a sender. It is None for a reaction that came
    off a phone backup: That path stores the reaction's own key id where the
    reactor belongs, so it names nobody (repair_stanza_ids.import_reactions)."""
    id: str | None = None
    me: bool = False


class ReactionOut(BaseModel):
    actors: list[ReactionActor] = []   # who they were, where that is recorded
    emoji: str
    count: int                   # how many people reacted with this emoji
    mine: bool = False           # one of them is me. Known only for reactions the
                                 # bridge saw live (db/schema.sql reactions), so a
                                 # false here means "not known to be mine"


class MessageOut(BaseModel):
    msg_id: int
    chat_id: str
    thread_id: int | None = None  # the conversation disentanglement put it in, so a
                                  # chat feed can name the thread a message belongs
                                  # to. NULL only for a message no run has cut yet.
    chat_name: str | None
    sender: str | None
    from_me: bool
    ts: int
    body: str | None
    is_media: bool
    media_path: str | None
    mime: str | None           # drives how the client renders media (image/video/…)
    media_kind: str | None = None  # our noun for the attachment (image/video/audio/…),
                                 # from classify.py: The only hint for media whose
                                 # bytes we never had, which carries no mime
    media_removed: bool = False  # media aged out of the cache → show a placeholder
    media_pending: bool = False  # media metadata only (e.g. wa-web sync) → bytes come
                                 # from the next full phone backup. Show a placeholder
    media_missing: bool = False  # the backup described the media but shipped no file
                                 # (WhatsApp purges old attachments from the phone).
                                 # Unlike media_pending, the bytes are never coming.
    archived: bool = False       # marked done (message_triage) → the client dims it
                                 # and `e` on it un-archives. Only ever true while
                                 # the archived lens is on: The default lens does
                                 # not return these rows at all.
    saved: bool = False          # user-bookmarked (saved_messages) → the Saved view
    is_status: bool = False      # a WhatsApp status update (from a `<phone>@status`
                                 # pseudo-chat), interleaved into the 1:1 on request
    reactable: bool = False      # full stanza id recovered → a native reply/reaction
                                 # can be addressed to it (else r falls back to quote)
    stanza_id: str | None = None  # WhatsApp's own message id. The app finds the row
                                  # its send became by it (bridge derivedMsgID)
    reactions: list[ReactionOut] = []  # emoji reactions on this message (from the
                                 # phone backup, emoji + count, no reactor name)
    # Reply/quote: Set when this message replies to another. reply_to_id is the
    # parent's msg_id when the parent is in the archive (→ client can jump to
    # it). reply_body/reply_sender feed the quoted-preview block (body falls
    # back to the snippet WhatsApp stored with the reply when the parent isn't
    # archived, a media-only parent has no body → reply_is_media placeholder).
    reply_to_id: int | None = None
    reply_sender: str | None = None
    reply_from_me: bool | None = None
    reply_body: str | None = None
    reply_is_media: bool = False
    # Outbound delivery/read state for my own messages: WhatsApp's ✓✓ ticks, from
    # the receipts the bridge captures live. 'sent' | 'delivered' | 'read', or None
    # when we have no receipt knowledge (an incoming message, or one sent before
    # the bridge was capturing: See server._tick_status). The counts are how many
    # distinct recipients acked, out of n_recipients, which is what makes a group's
    # "read by 3 of 11" meaningful. Both are 0 for a message with no receipts.
    status: str | None = None
    delivered_count: int = 0
    read_count: int = 0
    n_recipients: int = 0
    # A voice message, read instead of listened to (transcribe_voice.py). The
    # client keeps the transcript collapsed and shows the summary as the handle,
    # so both travel with the message rather than behind a second request.
    # transcript_summary is None under TRANSCRIBE_SUMMARY_MIN_WORDS: A short
    # message is its own summary.
    transcript: str | None = None
    transcript_lang: str | None = None
    transcript_words: int = 0
    transcript_summary: str | None = None
    # What an image shows and the text on it (describe_images.py), for its alt text.
    image_description: str | None = None
    image_text: str | None = None


# ------------------------------------------------------------------- threads --

class ChatCard(BaseModel):
    chat_id: str
    name: str | None
    n_participants: int | None  # distinct-speaker proxy (scope gate). Over-counts
    n_members: int | None = None  # true current group size from the roster. UI
                                   # prefers this, falls back to n_participants
    n_threads: int             # unread threads (threaded chats only)
    n_open: int = 0            # unread MESSAGES. The un-threaded chat's equivalent
                               # of n_threads, so both card kinds badge a count
    n_unread: int = 0          # WhatsApp-native unread messages in the chat (snapshot)
    n_msgs: int | None
    last_ts: int | None
    sort_ts: int | None = None  # what the chat list sorts by: last_ts, or when
                                # the chat woke from a snooze if that is later
    threaded: bool = False     # in-scope: Has threads (drills into threads).
                               # else a 1:1/small group → drills into raw messages.
    archived: bool = False     # chat-level archived (un-threaded chats). Hidden
                               # from the list until a newer message arrives.
    snoozed: bool = False      # chat-level snoozed (un-threaded chats). Hidden from
                               # the list (into "Snoozed") until snooze_until or a
                               # newer message. See db/schema.sql chat_snooze.
    snooze_until: int | None = None  # epoch the snooze runs until (set when snoozed)
    # The newest visible message, for the list row's preview line. A None
    # `preview` means that message carries no text, i.e. it is media: Visible
    # messages are one or the other. The sender fields say who to credit it to.
    # The client resolves the id/name and renders "You" itself.
    preview: str | None = None
    preview_sender: str | None = None
    preview_from_me: bool = False
    pinned: bool = False       # pinned on WhatsApp or here: Tops the list, every lens


class ChatPage(BaseModel):
    chats: list[ChatCard]
    total: int


class ThreadCard(BaseModel):
    thread_id: int
    chat_id: str
    chat_name: str | None
    label: str | None          # NULL until Phase C labels threads
    summary: str | None
    start_ts: int | None
    end_ts: int | None
    n_msgs: int                # visible messages the caller's lens SHOWS, since the
                               # card stands in front of exactly those. Only the
                               # conversation feed has a lens. Elsewhere the whole
                               # thread is what's shown, so it's the whole thread.
    n_done: int = 0            # visible messages that same lens is WITHHOLDING, so
                               # n_msgs + n_done is the thread's true size. Lets the
                               # feed size a thread by what it is while the card
                               # still counts what it stands in front of. 0 for
                               # every caller without a lens.
    n_senders: int             # counted under that same lens, as are top_senders
    n_unread: int = 0          # WhatsApp-native unread messages in this thread (snapshot)
    top_senders: list[str] = []  # up to 3 participants: Address book first, then
                                 # most-active-first (see server._top_senders)
    vip_senders: list[str] = []  # which of top_senders are in the address book,
                                 # so the card can pick them out by eye
    vip: bool = False          # someone from my phone ADDRESS BOOK speaks in it
                               # (see server._vip). Only the conversation feed's
                               # cards carry it. Elsewhere it defaults false,
                               # vip_senders is the one every caller gets.
    preview: str | None        # first message body (Phase A has no LLM summary yet)
    archived: bool = False     # read-through marker covers this thread's latest activity
    snooze_until: int | None = None  # epoch the snooze runs until. Only set on the
                                     # cards the "Snoozed" view returns (snoozed
                                     # threads are hidden from the normal lists)
    muted: bool = False        # only set on the cards the "Muted" view returns,
                               # a muted thread is hidden from every other list
                               # and from the chat feed, so elsewhere this is
                               # false by construction


class ChatMessages(BaseModel):
    """One chat as a conversation: Its most recent `n` visible messages in
    chronological order, plus a card for every thread those messages belong to.

    The drill-down for EVERY chat since the S4 design port, not just un-threaded
    ones. A threaded chat renders the same feed with its thread cards inline (see
    the design port). `threads` is only ever non-empty there."""
    chat_id: str
    chat_name: str | None
    n_msgs: int                # total visible messages in the chat
    n_members: int | None = None      # true group size (roster), for the drill-down header
    n_participants: int | None = None # distinct-speaker proxy fallback
    threaded: bool = False
    archived_cutoff_ts: int | None = None  # set when the chat resurfaced from
                                           # archive: Msgs up to here are hidden by
                                           # default (client offers "Show archived")
    n_done: int = 0            # visible messages the archive watermark is hiding
                               # right now, for the "N earlier messages done" pill.
                               # 0 whenever nothing is being hidden.
    n_threads: int = 0         # open threads in the WHOLE chat (_listed_sql), for
                               # the header. 0 for an un-threaded chat.
    has_open: bool = True      # is anything in this chat still to deal with?
                               # The lists' own predicate (triage_sql.open_sql),
                               # not something the client can derive: A snoozed
                               # message is hidden but not `archived`, and a
                               # fully-hidden chat is served whole (see
                               # _ScopeState.cutoff). Defaults open, so a
                               # response that predates the field can never
                               # bounce the client out of a chat.
    pinned: bool = False       # a pinned chat stays on the list when done, so
                               # its view stays put instead of moving on
    first_unread_id: int | None = None  # oldest message WhatsApp still counts as
                                        # unread: Where the "N new" divider goes
    offset: int = 0            # where this window starts, counting back from the
                               # newest message. Echoed rather than assumed: With
                               # `at` the server picks it, and the client pages
                               # off what it got (offset ± limit).
    messages: list[MessageOut]
    threads: list[ThreadCard] = []  # cards for the threads present in `messages`,
                                    # keyed back by MessageOut.thread_id


class SavedPage(BaseModel):
    """The user's saved/bookmarked messages, newest-saved first."""
    messages: list[MessageOut]
    total: int


class SaveIn(BaseModel):
    saved: bool                # desired state (idempotent set, not a toggle)


class SaveOut(BaseModel):
    msg_id: int
    saved: bool


class MsgIdsIn(BaseModel):
    """An explicit set of messages to act on. Triage is per-message, so this is
    the narrowest scope a gesture can name: Used by the Interests feed, where a
    card is a run of matched messages and often has no thread to archive."""
    msg_ids: list[int]


class SnoozeIn(BaseModel):
    """Snooze a thread/chat until `until` (epoch). The client computes it (the
    next local 06:00) so the wake time honours the user's timezone, not the
    server's. A newer message wakes the item earlier regardless."""
    until: int


class PushSubscriptionIn(BaseModel):
    """A browser's Web Push subscription, straight from `pushManager.subscribe()`
    (see web/src/lib/useNotify.ts). `endpoint` is the URL to POST a push to, and
    `keys` carries the p256dh/auth pair its payload is encrypted with. `ua` is
    ours, so a stale row can be told from the device it belongs to."""
    endpoint: str
    keys: dict[str, str]
    ua: str | None = None


class PushEndpointIn(BaseModel):
    """The one subscription to forget, when notifications are switched off."""
    endpoint: str


class AppFeedbackIn(BaseModel):
    """An idea or gripe about the app itself, typed into the hamburger menu.
    `url` and `view` say which screen it was written on, which is most of what
    makes a one-line note actionable later."""
    note: str
    url: str | None = None
    view: str | None = None


class ThreadFlagIn(BaseModel):
    """"This thread is cut wrong", in the reader's own words: The raw material
    for improving disentanglement. Required: The flag on its own says only that
    something is off, and the sentence is the whole point."""
    reason: str


class QaTurn(BaseModel):
    answer: str
    question: str


class ThreadAskIn(BaseModel):
    """A question about one thread. `history` is what was asked before in the
    same box, oldest first, so a follow-up like "and when?" has its context."""
    history: list[QaTurn] = []
    question: str


class ThreadAnswer(BaseModel):
    answer: str


class AskIn(BaseModel):
    """A question about the whole archive, with what was asked before in the
    same box, oldest first."""
    history: list[QaTurn] = []
    question: str


class AskCitation(BaseModel):
    """A message an answer rests on. `[n]` in the answer is the n-th of these."""
    chat_id: str
    chat_name: str | None
    msg_id: int
    snippet: str | None
    thread_id: int | None
    ts: int


class AskAnswer(BaseModel):
    answer: str
    citations: list[AskCitation]
    # What was searched for, and how long each stage took (rewrite, retrieve,
    # answer, total, and first_token: From the answer call to its first
    # words): For tuning, not shown.
    queries: list[str]
    timings_ms: dict[str, int]


class ThreadPage(BaseModel):
    """A flat list of thread cards. The Muted view: The one place threads are
    still listed away from the chat they belong to."""
    threads: list[ThreadCard]
    total: int


class ThreadDetail(BaseModel):
    thread_id: int
    chat_id: str
    chat_name: str | None
    label: str | None
    summary: str | None          # one-line gist
    summary_long: str | None     # length-adaptive recap
    start_ts: int | None
    end_ts: int | None
    n_msgs: int
    archived: bool = False
    muted: bool = False          # drives the drill-down's Mute/Unmute button
    archived_cutoff_ts: int | None = None  # resurfaced-from-archive watermark.
                                           # Msgs up to here hidden by default
    messages: list[MessageOut]


class SnoozedPage(BaseModel):
    """Everything currently snoozed, for the "Snoozed" view: Whole (un-threaded)
    chats and individual threads, each soonest-to-wake first. Both card kinds
    carry `snooze_until` so the view can show when they resurface."""
    chats: list[ChatCard]
    threads: list[ThreadCard]


class NotifyItem(BaseModel):
    """One thing worth interrupting for: An incoming message, or someone reacting
    to one of mine. Only the fields a browser notification renders plus what it
    takes to open the right screen when it is clicked."""
    kind: str                  # "message" | "reaction"
    msg_id: int                # the message itself, or the one reacted to
    chat_id: str
    chat_name: str | None
    thread_id: int | None      # where a click should land, when there is a thread
    # Who to name first: The message's author, or a reaction's reactor. None in a
    # 1:1, where the chat title is already them, and None for a reaction from a
    # phone backup, which records no reactor at all.
    sender: str | None
    body: str | None           # message text, or the message the reaction is on
    emoji: str | None          # reactions only
    # What the client needs to name an attachment that has no caption, so a photo
    # or a voice message doesn't draw an empty notification. media_duration is the
    # length in seconds, and only ever set on the live path (see db/schema.sql).
    media_kind: str | None
    media_duration: int | None
    ts: int


class NotifyPage(BaseModel):
    """What has arrived since `since`, newest last, already filtered down to what
    the reader asked to hear about (see server.notifications)."""
    items: list[NotifyItem]
    now: int                   # the server's clock, to use as the next `since`


# -------------------------------------------------------------------- search --

class SearchLine(BaseModel):
    """One message of a hit's excerpt. `body` carries `[...]` around the query's
    words, the markers the app's Snippet highlights."""
    msg_id: int
    sender: str | None
    from_me: bool
    ts: int
    body: str


class SearchHit(BaseModel):
    """A passage that matches, opened at its best message (`msg_id`)."""
    chat_id: str
    chat_name: str | None
    msg_id: int
    ts: int                    # the best message's time
    lines: list[SearchLine]    # the best message with a little context


class SearchPage(BaseModel):
    hits: list[SearchHit]
    # False when the hits are the merged retrievers' order, before (or without)
    # the model's re-ranking. The app shows those first and swaps them out.
    reranked: bool


class PersonHit(BaseModel):
    """One GROUP a query reaches through a PERSON rather than through its own
    name or its text: Someone whose name matches has posted in it.

    Participation, not the member list: WhatsApp's roster isn't stored (the
    bridge keeps a member COUNT only, see bridge/group.go), so "in common" here
    means you have both written in it."""
    chat_id: str
    chat_name: str | None
    people: str                # the matching participants, comma-joined
    msg_id: int                # their newest message: Where the row lands
    ts: int
    n: int                     # how many they have sent in this chat


class PersonHitPage(BaseModel):
    groups: list[PersonHit]


# Semantic search returns whole THREADS ranked by embedding similarity to the
# query (vs SearchHit's per-message keyword hits), so it reuses the thread card
# plus the cosine score.
# ----------------------------------------------------------------- interests --

class InterestCard(BaseModel):
    interest_id: int
    # Model-generated from the prose, never typed, and NULL when the naming call
    # could not run: The card drops its title line and shows the description
    # instead. See server._label_for / _name_unnamed, decision 28.
    label: str | None
    description: str | None
    subscribed: bool
    n_hits: int                # accepted, not archived/snoozed
    last_ts: int | None        # newest accepted hit, and what the list sorts on
    judging: bool = False      # a capped first pass is running right now, so
                               # n_hits is still filling in: The client polls
                               # until this clears rather than showing "0 hits"
    # Term expansion came back empty, so this interest searches for nothing and
    # its empty feed is a fault, not an answer. The two look identical otherwise,
    # and only one of them is worth rewording for. See db/schema.sql interests.
    expand_failed: bool = False


class InterestPage(BaseModel):
    interests: list[InterestCard]
    total: int
    # Candidates from the nightly clustering (suggest_interests.py), rendered as
    # a separate tier below the tracked ones. Carried in the same response
    # because they are always shown together, and `total` stays the count of
    # what the reader actually tracks.
    suggestions: list[InterestCard] = []


class HitCard(BaseModel):
    """A run of accepted messages in one chat, rendered with its context.

    The message is the unit of truth (the judge votes per message), but a bare
    message is often unreadable: "yes, still free" says nothing on its own. So a
    card carries the neighbouring messages too and marks which of them are the
    matches. Consecutive matches collapse into ONE card: Eight hits in the same
    conversation are one thing to read, not eight."""
    chat_id: str
    chat_name: str | None
    thread_id: int | None      # a thread to open only exists for the threaded 13%
    ts: int                    # first match in the run, for ordering
    match_ids: list[int]       # which of `messages` the judge accepted
    reason: str | None         # judge's one-liner for the first match
    relevant: bool | None      # the reader's own label, once given
    feedback_reason: str | None = None  # ...and their words on why, if any
    messages: list[MessageOut]  # matches + context, chronological


class InterestDetail(BaseModel):
    interest_id: int
    label: str | None            # see InterestCard.label
    description: str | None
    subscribed: bool
    version: int
    n_hits: int
    # Accepted hits the triage filter is hiding: The same number whichever way
    # the Archived toggle is set, so the page can offer the toggle rather than
    # blame the prose. Interests own no dismissal, so archiving a chat months ago
    # hides a backfill into it (decision 1).
    n_archived: int = 0
    judging: bool = False      # see InterestCard.judging
    expand_failed: bool = False  # see InterestCard.expand_failed
    cards: list[HitCard]
    # A suggestion, whose feed is a capped sample of the newest `preview_cap`
    # candidates rather than a full pass. The page has to say so: Three hits from
    # a sample is not the same claim as three hits from the whole archive.
    preview: bool = False
    preview_cap: int = 0


class InterestIn(BaseModel):
    """Create or edit. Changing `description` bumps the interest's version, which
    re-expands terms and re-judges: The prose is what the judge reads.

    One box, one field: The list title is always derived from the prose and can
    never be sent, so an interest cannot be given a name that stops describing
    what it collects (decision 28). `subscribed` is deliberately absent too:
    POST /{id}/track is the only way to take an interest up, because setting the
    flag through here would bump the version and discard every cached verdict on
    the way."""
    description: str


class FeedbackIn(BaseModel):
    """The reader's verdict on a CARD, and the ground truth the judge is scored
    against (decision 13). `relevant=None` clears it.

    Takes every match in the card, not one message: A run of matches renders as
    one card, so "not relevant" is a judgment on all of them. Labelling only the
    first would leave the rest silently unlabelled and quietly shrink the gold
    set on exactly the busiest conversations.

    `reason` is the reader's own words on why a card is wrong, which term pulled
    it in, which sense of the word the judge took. The label says a verdict was
    wrong. Only this says what about it was. Optional, and cleared with the
    label."""
    msg_ids: list[int]
    relevant: bool | None
    reason: str | None = None


class InterestTerm(BaseModel):
    """Debug only, behind the UI's debug flag. Retrieval internals are not
    something a reader should have to understand: See decision 15."""
    term: str
    judged: int
    accepted: int
    only: int                  # accepts no other term catches
    cost: int                  # messages no other term put in front of the judge

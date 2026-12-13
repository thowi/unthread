# Cleanup backlog: Unify the drifted fix patterns

Audit 2026-07-23, after the duplicate/archive/ID fix batches. Each of those
fixes was applied at the site that surfaced the bug. This file lists the
sibling sites that still carry the pre-fix pattern, plus generalizations that
make the fix structural instead of per-site. Companion to
a private quality backlog (retrieval quality). This one is
code health and latent correctness.

## Status (2026-08-05: Everything here is done)

**Shipped:** A1, A2, A3, A4, A5 (server), B1, B2, B3, B4 (web). Server fixes
verified by `scratchpad/archive_snooze_test.py` (17/17). Web verified in-browser.
A5 is a behavioral change (isolated commit): See its section.

**B3 closed by deletion, not by the fix.** It asked to dedupe `ThreadCardView`
between `ChatThreads.tsx` and `TopicDetail.tsx`. Interests PR5 deleted the Topics
surface, so the second copy is gone and there is nothing left to share. Kept
below as written, because "the duplication resolved itself" is the useful record.

**B4 finished 2026-08-05**, structurally rather than per-site. The first pass
unwrapped the four `toOf`s it touched and left an explanatory comment at each.
The five written since (Search, Snoozed, Saved, and both Interests pages) went on
carrying `useCallback`. The rule now lives once, in useListNav's header: `toOf`
and `onOpen` are read through refs and need no stable identity, every other
handler in `opts` feeds the register effect's deps and does. With that written
down the per-site comments came out, and a remaining `useCallback` reads as a
claim that identity is load-bearing, which is the point of removing the ones
where it isn't.

**B2 done, scoped to the on-list family.** The triage mutations split into two
families: *on-list* (archive-from-list, snooze/unsnooze, per-thread toggle) that
must carry the race guard, and *navigate-away / confirm-modal* (ThreadView &
ChatMessages archive, ChatThreads.archiveChat) that don't. `lib/triage.ts
useTriageMutation` bakes the guard in. The 7 on-list mutations use it, the
others stay explicit + annotated with why they opt out. Roughly
LOC-neutral: The value is that the guard is structural, not that it's shorter.

The two invariants the fixes converged on:

1. **Identity: Canonicalize before comparing.** Never key on a lossy or
   context-dependent form (truncated stanza id, display name, LID vs PN).
2. **Hidden state is a comparison.** Archive/snooze is
   `marker_ts >= activity_ts`. It is only correct when the stamp and every
   compare use the SAME definition of activity.

Section A is invariant 2 on the server. Section B is the web mutation layer.
Section C is what is already clean, so future audits don't re-litigate it.

---

## A. Server: One "latest activity" definition per level

`server.py` today has five variants of "the thread/chat's latest activity":

| Site | Role | Expression | Status |
|---|---|---|---|
| `_thread_active_ts` (used by `_archived_sql`, `_thread_snoozed_sql`, `archive_thread`, `_archive_where`) | compare + archive stamp | MAX(incoming ts), fallback `last_active_ts` | canonical |
| `snooze_thread`, `_snooze_where` | snooze stamp | raw `t.last_active_ts` | **stale (A1)** |
| `list_snoozed` threads_sql | compare | raw `t.last_active_ts` | **drifted (A2)** |
| `list_chats` `incoming_expr` | compare (archived/snoozed/woke) | MAX(visible incoming), fallback any-sender | canonical, chat level |
| `list_snoozed` chats_sql | compare | `last_expr` (any sender) | **drifted (A3)** |

Proposed end state: Exactly two helpers, `_thread_active_ts` and a new
`_chat_active_ts`, used for every stamp AND every compare at their level.

### A1. Thread snooze stamps stale `last_active_ts` (latent bug)

Same family as the archive fix `e1bf5a7` (#60), unfixed on the snooze path.
`snooze_thread` (~line 1091) and `_snooze_where` (~1116) stamp
`snoozed_at_ts = t.last_active_ts`, but `_thread_snoozed_sql` compares
against `_thread_active_ts`.

**Failure:** live sync appends incoming messages without re-clustering, so
`last_active_ts` lags. The snooze row lands with
`snoozed_at_ts < _thread_active_ts`, the predicate is false from the first
moment, and the snooze silently does nothing: The optimistic drop hides the
thread, the next refetch revives it. Looks exactly like the
"archived but still unread" bug, on `w` instead of `e`.

**Fix:** stamp via `INSERT ... SELECT {_thread_active_ts()} FROM threads t`,
the same shape `archive_thread` and `_archive_where` use now.

**Verify (seed DB):** create a thread, INSERT a newer incoming message
directly (no re-thread), snooze it. The thread must leave the list and appear
in `/api/snoozed`. Then INSERT an even newer incoming message: It must wake.

### A2. Snoozed view has its own thread-snooze predicate

`list_snoozed` threads_sql (~1309) filters on
`sz.snoozed_at_ts >= t.last_active_ts` instead of `_thread_snoozed_sql`.
Once A1 stamps `_thread_active_ts` (>= `last_active_ts`), that filter is
trivially true: A thread woken by a new incoming message stays listed in
Snoozed AND in the main list until the next re-cluster.

**Fix:** replace the until+activity conditions with `{_thread_snoozed_sql()}`
(keep the JOIN for `snooze_until`). Land together with A1.

**Verify:** snooze a thread, INSERT a newer incoming message. It must appear
in the chat's thread list and NOT in `/api/snoozed`.

### A3. Chat-level activity has three variants, one makes a chat invisible everywhere

`list_chats` compares archived/snoozed/woke against `incoming_expr`
(visible + incoming only). The Snoozed view chats_sql (~1333) compares
against `last_expr` (any sender). Stamps (`archive_chat`, `snooze_chat`)
write MAX(any visible).

**Failure:** reply from WhatsApp to a snoozed un-threaded chat. The from-me
message bumps `last_expr` past the stamp, so the Snoozed view drops the chat,
while `list_chats` keeps hiding it (incoming unchanged, by design). The chat
is invisible in every view until the snooze lapses.

**Fix:** add `_chat_active_ts(alias="c")` mirroring `_thread_active_ts`
(with `_VISIBLE_MSG`). Use it in `list_chats` (`archived_expr`,
`snoozed_where`, `woke_where`), in the Snoozed-view chats_sql, and in both
chat stamps. Delete the inline `incoming_expr`/`last_expr` copies.

**Verify:** snooze an un-threaded chat. INSERT a from-me message: It must
stay in `/api/snoozed` and stay hidden from `/api/chats`. INSERT an incoming
message: It must wake into `/api/chats` and leave `/api/snoozed`.
Also re-verify undo-archive (`prev_chat_ts` peel-back) still restores.

### A4. `thread_detail` re-implements the activity query in Python

~Lines 830-835 hand-roll MAX(incoming)+fallback, duplicating
`_thread_active_ts`. Fold `{_thread_active_ts()} AS active_ts` into the head
SELECT and drop the extra query. Pure refactor.

**Verify:** resurfaced-archive behavior unchanged: Archived thread + newer
incoming shows only post-marker messages, `include_archived=1` shows all.

### A5. (minor) Invisible rows can hold a thread unread

`thread.py` clusters every `is_meta = 0` row, including bodyless
fileless-media rows the UI hides. `_thread_active_ts` counts them, the
chat-level expression does not (it requires `_VISIBLE_MSG`). An invisible
row can keep an archived thread resurfaced with nothing to show.

**Fix:** add the visibility predicate to `_thread_active_ts`, aligning both
levels. Do it as its own commit: It slightly changes archive semantics.

**Verify:** on a prod snapshot, diff `archived` per thread before/after.
Only threads whose newest incoming row is invisible may flip.

---

## B. Web: One triage-mutation pattern

### B1. `useSnooze` predates the race fix (latent race)

Same family as the archive race `8195721` (#57). `lib/useSnooze.ts` fires
raw promises: No `cancelQueries`, invisible to `qc.isMutating()` (so
`invalidateWhenIdle` can't even see it), and `refresh()` runs immediately
per action.

**Failure:** two quick snoozes. The first one's refetch lands after the
second's optimistic drop and revives it. Also, an in-flight list fetch
started before a single snooze can overwrite its optimistic drop.

**Fix:** route snooze/unsnooze through the same mutation helper as archive
(B2). Converting to `useMutation` is what makes `isMutating()` count them.

**Verify (seed DB):** snooze two chats in quick succession via keyboard.
Both must stay gone after settle. Repeat for threads and for unsnooze in the
Snoozed view.

### B2. Extract one triage-mutation helper

Four hand-rolled copies of the same skeleton, one incomplete:
`ChatList.archiveChat`, `ChatThreads.toggleArchive` (+ its `archiveChat`),
`TopicDetail.toggleArchive`, and `useSnooze` (missing the race guards).
The skeleton: Cancel in-flight fetches, optimistic drop, rollback on error,
undo toast, `invalidateWhenIdle`.

**Fix:** `useTriageMutation({ mutationFn, cancelKeys, drop, undoLabel,
undoFn, invalidateKeys })` in `lib/optimistic.ts`, returning the
`useMutation`. The race guards become structural: A future triage action
(pin? mute?) can't forget them.

**Verify:** re-run the #57 rapid-archive check and the B1 rapid-snooze check
on chats, chat-threads, and topic lists. Undo still restores in each.

### B3. `ThreadCardView` is duplicated: MOOT, one copy was deleted

`ChatThreads.tsx` and `TopicDetail.tsx` carry near-identical private copies.
Only the names line differs: Top senders vs `chat_name · top senders`.

**Fix:** one `components/ThreadCardView.tsx` with a `showChatName` prop
(TopicDetail passes true).

**Verify:** both views render the correct names line, hover actions, swipe,
focus ring, and archived opacity unchanged.

### B4. Manual memoization cleanup: DONE 2026-08-05

React Compiler is on (`e14946b`). Page-level `useCallback`s (`toOf`,
`onArchive`, `onSnooze`, `refresh*`) exist for stability that `useListNav`
already neutralizes via refs, and the compiler now memoizes regardless.
Remove those first. Audit `lib/` and `nav/` individually: `useCallback(fn,
[])` promises never-changing identity, which compiler memoization does not.
Keep any whose identity feeds effect deps or the KeyNav register contract.

**Verify:** typecheck + build, then a full keyboard smoke: j/k/arrows,
Enter, e, w, a, s, c, q, r, z, Esc/u, 1-4, across chats/topics/thread/
messages views. Watch for effect re-fire loops in the console.

---

## C. Already clean, don't re-litigate

- **key_id canonicalization:** single choke point (`_KEY_CANON_LEN` in
  `ingest.py`). No scattered `[:17]`.
- **`messages.stanza_id` vs `key_id`:** intentional pair, not cruft. Full
  wire id for outbound addressing, 17-char canonical key for dedup and reply
  matching. Widening `key_id` would break both.
- **MessageCard:** one shared component across thread, chat-messages, and
  Saved views.
- **`bridge/shape.go`:** was mirrored on purpose against the extension's
  `shape.js`. The extension was deleted 2026-08-07, so shape.go is now the sole
  definition of the envelope. Its parity unit tests still earn their keep: The
  identity rules they pin are what the PHONE path dedups against.
- **LID:** forward fix built (`baf8ce8`, dark until a bridge redeploy),
  reconciliation plan in [lid-dedup.md](lid-dedup.md). Nothing further here.

## Suggested order: All worked through, kept for the record

1. A1+A2 (one commit, fixes a user-visible latent bug pair).
2. B1+B2 (one commit, fixes the snooze race by generalizing).
3. A3 (chat-level helper, its own commit).
4. B3, A4 (pure dedup/refactor).
5. A5, B4 (semantic-shift + wide-touch cleanups, each isolated).

This file is now history rather than a queue. Add to it only from a fresh audit:
its value was never the list, it was the two invariants at the top, which are
what a new fix should be checked against.

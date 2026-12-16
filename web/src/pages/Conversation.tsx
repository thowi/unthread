import {
  memo, useCallback, useEffect, useLayoutEffect, useRef, useState,
} from "react";
import {
  ActionIcon, Anchor, Button, Center, Group, Loader, Text, Tooltip,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  IconAlarmSnooze, IconArchive, IconArrowBackUp, IconArrowDown, IconArrowLeft,
  IconArrowUp, IconBell, IconBellOff, IconBookmark, IconBookmarkFilled,
  IconCheck, IconCopy, IconPencil, IconPin, IconPinnedOff, IconSearch,
} from "@tabler/icons-react";
import {
  useInfiniteQuery, useMutation, useQuery, useQueryClient, keepPreviousData,
} from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, canEdit, ChatPage, MessageOut, ThreadCard } from "../api/client";
import {
  dropThreadFromFeed, editMessages, optimisticEdit,
} from "../lib/optimistic";
import { invalidateTriage, useTriageMutation, TRIAGE_KEYS } from "../lib/triage";
import { useChatName, useContactNames, resolveMentions } from "../lib/contacts";
import { soleLink } from "../lib/linkify";
import { toggleAudio } from "../lib/media";
import { searchHref, useSearchQuery } from "../lib/search";
import { useListNav } from "../nav/useListNav";
import { KEEP_PANE } from "../nav/KeyNav";
import { chatBelow, chatHref } from "../nav/openChat";
import { useOrigin } from "../nav/origin";
import { usePane } from "../nav/Pane";
import { useSend } from "../lib/useSend";
import { Avatar } from "../components/Avatar";
import { Composer } from "../components/Composer";
import { ScheduledSends } from "../components/ScheduledSends";
import { ReactionModal } from "../components/ReactionDetails";
import { DayLine } from "../components/DayLine";
import { Pill } from "../components/Pill";
import { TOOLBAR_BTN } from "../components/toolbarButton";
import { FeedPill } from "../components/FeedPill";
import { MessageBubble } from "../components/MessageBubble";
import { MediaViewerProvider } from "../components/MediaViewer";
import { ThreadInline } from "../components/ThreadInline";
import { ActionSheet, SheetAction } from "../components/ActionSheet";
import { SwipeActions, doneSwipe, replySwipe, snoozeSwipe } from "../nav/SwipeActions";
import { copyText } from "../lib/clipboard";
import { useSaveToggle } from "../lib/useSaved";
import { useSnooze } from "../lib/useSnooze";
import { useMute } from "../lib/useMute";
import { usePin } from "../lib/usePin";
import { showUndoable } from "../lib/undo";
import { dayLabel } from "../lib/dates";
import {
  chatDraftKey, usePersistedBool, useArchivedView, useDraftChats,
} from "../lib/usePersisted";

// One chat, as a conversation. Every chat opens here now: The threaded ones no
// longer drill into a list of threads, they drill into their own messages with
// the threads named inline (the design port, stage 4).
//
// What the feed is made of: a day separator, a "N new" line at WhatsApp's own
// read watermark, a ThreadInline card standing in for a whole thread, and the
// loose messages of the threads too short to get one.
//
// The threshold. At or above it a thread COLLAPSES: Its messages leave the feed
// and the card is all you see of it, because reducing the noise of a busy chat
// is the entire point of threading it. Below it the messages stay loose, since
// half our threads are 1-2 messages and a card there costs a row to say what the
// bubble under it already said: For a singleton the summary is a paraphrase
// ("Happy Halloween wishes to all" over the message wishing everyone a happy
// Halloween), and two messages are a remark and its reply, read in one glance.
// Those 2,673 loose messages are the chatter layer the design assumed.
//
// The count is the thread's real size (`n_msgs + n_done`), not the slice the
// lens is showing. A thread that has been read down to its last message is still
// that thread, and shedding its card exactly when one new message lands is
// backwards: That is the moment you most need to know what it belongs to. Only
// threads that were never big enough stay loose (the design port). The card
// still COUNTS what it stands in front of: See ThreadInline.
const MIN_THREAD_CARD = 3;

// One window of history. The feed pages: 147 of my chats hold more than a
// hundred visible messages, and before this the newest hundred was the whole of
// the app: 92% of the archive had no route to it at all.
const PAGE = 100;

// How close to an edge of the loaded window a scroll gets before the next one is
// fetched. Roughly a screen, so the messages are there by the time you reach them.
const LOAD_NEAR = 600;

// How much history "Oldest" is willing to walk in before it lands. It pulls the
// windows one at a time, so a big chat is a real wait and a real amount of DOM,
// past this the start of the chat isn't a place you meant to go, and the pill
// stays away. It never appears with the archived lens on at all: "everything,
// from the beginning" is years of reading rather than a destination.
const OLDEST_MAX = 1000;

// What the j/k cursor walks: The loose messages AND the thread cards, in the
// order they appear (stage 5). One flat list, so a card is reachable without the
// mouse and `e`/`b`/`m` on it mean the thread rather than the message.
type NavItem =
  | { kind: "msg"; m: MessageOut }
  | { kind: "thread"; t: ThreadCard };

type Row =
  | { kind: "day"; key: string; label: string }
  | { kind: "unread"; key: string }
  | { kind: "done"; key: string }
  | { kind: "thread"; key: string; t: ThreadCard; nav: number }
  | { kind: "msg"; key: string; m: MessageOut; nav: number; first: boolean };

// The two landmarks the feed can be jumped to, and the row ids the buttons
// scroll to. Both are older than the newest message, so "Latest" is the third
// direction rather than one of these.
const UNREAD_ID = "feed-unread";
const OPEN_ID = "feed-open";

// One thing in the feed before the dividers go in. `ts`/`id` are where it sorts,
// and for a card they are its NEWEST loaded message: The card takes that
// message's slot, so a thread being added to right now sits at the bottom of the
// feed where you will see it grow, instead of staying up at the hour it opened.
//
// Reading the position off the loaded messages rather than off `end_ts` is what
// keeps it honest when the window does not reach the present (a `?m=` deep link
// parks it mid-history): The card cannot then be sorted below messages that are
// not on screen.
type Entry =
  | { kind: "msg"; m: MessageOut; ts: number; id: number }
  | { kind: "thread"; t: ThreadCard; ts: number; id: number };

function buildFeed(
  messages: MessageOut[], threads: Map<number, ThreadCard>, firstUnread: number | null,
): { rows: Row[]; nav: NavItem[] } {
  // `threads` holds exactly the ones at or above MIN_THREAD_CARD, so being in it
  // IS the test for collapsing: Those messages never reach the feed.
  const entries: Entry[] = [];
  const cards = new Map<number, Entry>();
  messages.forEach((m) => {
    const t = m.thread_id != null ? threads.get(m.thread_id) : undefined;
    if (!t) {
      entries.push({ kind: "msg", m, ts: m.ts, id: m.msg_id });
      return;
    }
    // Chronological in, so each message of a collapsed thread just moves its
    // card further down until the last one leaves it in place.
    const at = cards.get(t.thread_id);
    if (at) {
      at.ts = m.ts;
      at.id = m.msg_id;
      return;
    }
    const card: Entry = { kind: "thread", t, ts: m.ts, id: m.msg_id };
    cards.set(t.thread_id, card);
    entries.push(card);
  });
  // Same order the server sorts by, and every id here is distinct: a card's is
  // its newest message, and that message is not in the feed itself.
  entries.sort((a, b) => a.ts - b.ts || a.id - b.id);

  // The watermark is a message that may now be inside a collapsed thread, so the
  // line goes where it falls in TIME rather than above a bubble that isn't
  // rendered. A card that swallowed unread messages carries its own count.
  const unread = firstUnread != null
    ? messages.find((m) => m.msg_id === firstUnread) : undefined;

  // Where the messages you have already dealt with stop. Only drawn with the
  // archived lens on, where done and open messages are interleaved and nothing
  // else tells them apart at a glance, and only when something done actually
  // precedes it, so a chat with no history behind it gets no line.
  const isDone = (e: Entry) => e.kind === "thread" ? e.t.archived : e.m.archived;

  const rows: Row[] = [];
  const nav: NavItem[] = [];
  let day = "";
  let lastSender: string | null = null;
  let unreadDone = false;
  let sawDone = false;
  let openLine = false;
  entries.forEach((e) => {
    const d = dayLabel(e.ts);
    if (d !== day) {
      rows.push({ kind: "day", key: `d${e.id}`, label: d });
      day = d;
      lastSender = null;
    }
    if (!openLine && sawDone && !isDone(e)) {
      rows.push({ kind: "done", key: `o${e.id}` });
      openLine = true;
      lastSender = null;
    }
    sawDone = sawDone || isDone(e);
    if (!unreadDone && unread
        && (e.ts > unread.ts || (e.ts === unread.ts && e.id >= unread.msg_id))) {
      rows.push({ kind: "unread", key: `u${unread.msg_id}` });
      unreadDone = true;
      lastSender = null;
    }
    if (e.kind === "thread") {
      rows.push({ kind: "thread", key: `t${e.t.thread_id}`, t: e.t, nav: nav.length });
      nav.push({ kind: "thread", t: e.t });
      lastSender = null;
      return;
    }
    // A run is one person talking without interruption. Anything that breaks the
    // flow above resets it, so the name reappears under a divider.
    const who = e.m.from_me ? "me" : e.m.sender ?? "?";
    rows.push({
      kind: "msg", key: `m${e.m.msg_id}`, m: e.m, nav: nav.length, first: who !== lastSender,
    });
    nav.push({ kind: "msg", m: e.m });
    lastSender = who;
  });
  return { rows, nav };
}

function Conversation() {
  const { chatId = "" } = useParams();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { scrollRef } = usePane();
  const narrow = useMediaQuery("(max-width: 899px)") ?? false;
  const [params, setParams] = useSearchParams();
  // Opened from a search hit: `q` came along so the list pane keeps the results,
  // and it makes this chat's "up" the results rather than the whole chat list.
  const q = useSearchQuery();
  // Same idea for every other list a chat can be opened from (Saved, Snoozed, an
  // interest): "up" is where you came from, else the chat list. Without it, one
  // Esc out of a saved message landed in Chats and the list you were working was
  // gone (nav/origin).
  const origin = useOrigin();
  const back = origin ?? (q ? searchHref(q) : "/chats");
  // The message a search hit (or a deep link) points at. Part of the query key,
  // because it decides WHICH window of the chat we open on: Anything but the
  // newest hundred needs the server to say how far back it is.
  const jumpTo = params.get("m");
  // Status updates live in a `<phone>@status` sibling of a 1:1 chat; the toggle
  // interleaves them into the conversation (server-side), tagged in each card.
  const isIndividual = chatId.endsWith("@s.whatsapp.net");
  const [showStatus, setShowStatus] = usePersistedBool("messages:status", false);
  const includeStatus = isIndividual && showStatus;
  // "Open only" and the chat list's Open chip are the same idea, so they are the
  // same state: The app-global archived lens. Flipping either moves the other,
  // and the yellow banner stays honest about which one you are in.
  const [showArchived, setShowArchived] = useArchivedView();
  // `?all=1`: see this chat whole for this visit, whatever the lens says. A
  // search row that matched a chat by NAME sets it, because that chat can be one
  // where everything is already done, and the bounce below then turned the
  // result into a chat that opened and closed again (feedback #4). Read off the
  // URL rather than held in state: It belongs to the arrival, so it goes when
  // you navigate on, with no mount to reset it in.
  const seeArchived = showArchived || params.get("all") === "1";
  // The pill and `o` both flip the EFFECTIVE lens, so the first click after a
  // reveal goes back to Open only instead of turning the global lens on. `?all=1`
  // goes with it: It described the arrival, and you have just overruled it.
  const toggleArchived = () => {
    if (params.has("all")) {
      const next = new URLSearchParams(params);
      next.delete("all");
      setParams(next, { replace: true });
    }
    setShowArchived(!seeArchived);
  };
  // A window at a time, walking backwards. `offset` counts back from the newest
  // message, so "next" is older and "previous" is newer: The reverse of a
  // normal list, and why the pages read newest-first below. The first window is
  // the server's to choose: with `at` it is the one holding the linked message.
  const {
    data, isLoading, hasNextPage, isFetchingNextPage, fetchNextPage,
    hasPreviousPage, isFetchingPreviousPage, fetchPreviousPage,
  } = useInfiniteQuery({
    queryKey: ["chat-messages", chatId, includeStatus, seeArchived, jumpTo],
    queryFn: ({ pageParam }) => api.chatMessages(chatId, {
      limit: PAGE, offset: pageParam ?? 0,
      at: pageParam == null && jumpTo ? Number(jumpTo) : null,
      includeStatus, includeArchived: seeArchived,
    }),
    initialPageParam: null as number | null,
    // The window's own end against the chat's total, so the last page never has
    // an empty one after it. Measured by the window we ASKED for rather than by
    // what came back: an optimistic drop edits a cached page's messages, and
    // reading the array would take an emptied page as "there is more history"
    // and fetch offset 0 all over again. The two only ever differ on a short
    // page, which happens at the end of the chat, where offset + PAGE has
    // already passed n_msgs anyway.
    getNextPageParam: (last) => {
      const end = last.offset + PAGE;
      return end < last.n_msgs ? end : undefined;
    },
    getPreviousPageParam: (first) =>
      first.offset > 0 ? Math.max(0, first.offset - PAGE) : undefined,
    placeholderData: keepPreviousData,
  });
  // Send: The composer, the reply target and my queued sends. Above the list it
  // feeds into, because those sends are part of it.
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const send = useSend(
    chatId, ["chat-messages", chatId, includeStatus, seeArchived, jumpTo],
    chatId ? chatDraftKey(chatId) : null, composerRef);
  // Called bare below, not as `send.withPending(…)`: React Compiler would key
  // the feed on all of `send`, which changes with every reply and reaction.
  const { withPending } = send;
  // Who `@` can offer in the composer. Groups only: In a 1:1 there is one other
  // person and singling them out says nothing the chat doesn't already. Held for
  // the session, since it only changes when somebody new speaks.
  const { data: mentionable } = useQuery({
    queryKey: ["chat-people", chatId],
    queryFn: () => api.chatPeople(chatId),
    enabled: chatId.includes("@g.us"),
    staleTime: 5 * 60_000,
  });
  // Pages run newest → oldest, so read them backwards for one chronological
  // list. They can overlap (a centred `at` window doesn't land on a page
  // boundary), and the same message must not appear twice.
  const pages = data?.pages ?? [];
  const head = pages[0];
  const pinned = head?.pinned ?? false;
  const fetched: MessageOut[] = [];
  const seen = new Set<number>();
  for (let i = pages.length - 1; i >= 0; i--) {
    for (const m of pages[i].messages) {
      if (seen.has(m.msg_id)) continue;
      seen.add(m.msg_id);
      fetched.push(m);
    }
  }
  // My queued sends are merged in HERE, before anything reads the list: The feed
  // builder, the nav cursor and the jump-to all count messages, and a bubble the
  // feed can see but the cursor can't is worse than no bubble.
  const messages = withPending(fetched);

  const threads = new Map(pages
    .flatMap((p) => p.threads)
    .filter((t) => t.n_msgs + t.n_done >= MIN_THREAD_CARD)
    .map((t) => [t.thread_id, t]));
  const { rows, nav } = buildFeed(messages, threads, head?.first_unread_id ?? null);
  // Whether there is a landmark to offer at all. Read off the built feed rather
  // than off the response, so a button never points at a line the current window
  // doesn't hold. Here, before the hooks below: React Compiler assumes `.some`
  // changes `rows`, and caches none of the feed if a hook sits in between.
  const hasUnread = rows.some((r) => r.kind === "unread");
  const hasDoneLine = rows.some((r) => r.kind === "done");
  const chatName = useChatName(chatId, head?.chat_name);
  const names = useContactNames();

  // `e` with no message focused archives the whole chat and moves on: To the
  // chat below it when the chat list is beside this pane, else to the overview,
  // which refetches via the ["chats"] invalidation. It navigates away on
  // success, so it leaves this view behind and needs no triage race guard
  // (unlike the per-thread archive below, which stays put).
  const archive = useMutation({
    mutationFn: () => api.archiveChat(chatId),
    // Hide the chat in the overview cache before we navigate there, so it's
    // already gone when the list paints (no post-navigation flicker). Which
    // chat is next is read first, while the list still has this one's row.
    // A pinned chat keeps its row in the list, so there is nowhere to move on to.
    onMutate: () => ({
      next: pinned ? undefined : chatBelow(chatId),
      rollback: optimisticEdit<ChatPage>(qc, ["chats"], (d) => ({
        ...d,
        chats: d.chats.map((c) =>
          c.chat_id === chatId
            ? { ...c, archived: true, n_threads: 0, n_open: 0 } : c),
      })),
    }),
    // Say so when it fails. Without this the optimistic edit just rolls back and
    // the chat sits there looking untouched, which is how three archives that
    // 500'd on a locked DB read as "the button does nothing" (2026-07-31).
    onError: (_e, _v, ctx) => {
      ctx?.rollback();
      notifications.show({ color: "red", message: "Couldn't mark done", autoClose: 2500 });
    },
    onSuccess: (r, _v, ctx) => {
      showUndoable("Chat done", () =>
        api.unarchiveChat(chatId, r.undo_ts).then(() => invalidateTriage(qc)));
      if (ctx.next) navigate(chatHref(ctx.next), { replace: true });
      else if (!pinned) navigate("/chats");
    },
    onSettled: () => invalidateTriage(qc),
  });

  // Per-thread archive stays on this page, so it takes the triage race guard.
  // Only the archive direction is undoable. Un-archiving just refreshes.
  const toggleThread = useTriageMutation({
    mutationFn: (t: ThreadCard) =>
      t.archived ? api.unarchiveThread(t.thread_id) : api.archiveThread(t.thread_id),
    cancelKeys: [["chat-messages", chatId]],
    invalidateKeys: TRIAGE_KEYS,
    // Same rule as archiveMsg below, and the same one mute and snooze already
    // follow: Drop the card the moment you ask, not when the refetch lands. The
    // server call is ~10ms, but TRIAGE_KEYS then refetches this whole infinite
    // query, and without a drop the card sat there for all of it, which is why
    // marking a 3-message thread done felt slower than marking one message done.
    drop: (t) => seeArchived || t.archived ? undefined
      : dropThreadFromFeed(qc, t.thread_id),
    onDone: (_r, t) => {
      if (!t.archived) {
        showUndoable("Thread done", () =>
          api.unarchiveThread(t.thread_id).then(() => invalidateTriage(qc)));
      }
    },
  });

  // One message done, or open again. The narrowest scope triage has, and the
  // only one that reaches a message whose thread is too short to get a card
  // (MIN_THREAD_CARD): Without this, the 8% of the corpus in those threads had
  // no handle short of archiving the whole chat. It TOGGLES, because with the
  // lens off you are looking at done messages and `e` on one has to mean the
  // only thing left to want.
  const archiveMsg = useTriageMutation<MessageOut>({
    mutationFn: (m) =>
      m.archived ? api.unarchiveMessages([m.msg_id]) : api.archiveMessages([m.msg_id]),
    cancelKeys: [["chat-messages", chatId]],
    invalidateKeys: TRIAGE_KEYS,
    // Only worth dropping while the lens is hiding done messages: With "Open
    // only" off the message stays on screen either way (and un-archiving never
    // removes anything).
    drop: (m) => seeArchived || m.archived ? undefined
      : editMessages(qc, ["chat-messages", chatId],
          (ms) => ms.filter((x) => x.msg_id !== m.msg_id)),
    onDone: (_r, m) => {
      if (m.archived) return;  // re-opening is its own undo
      showUndoable("Message done", () =>
        api.unarchiveMessages([m.msg_id]).then(() => invalidateTriage(qc)));
    },
    onFail: () =>
      notifications.show({ color: "red", message: "Couldn't mark done", autoClose: 2500 }),
  });

  const { isSaved, toggle } = useSaveToggle();
  const { snoozeChat, snoozeThread } = useSnooze();
  const { muteThread } = useMute();
  const { togglePin } = usePin();
  const onPinPage = useCallback(
    () => togglePin(chatId, pinned), [togglePin, chatId, pinned]);
  // Moves on like the chat's own "done" (see archive). The next chat is read
  // first, while the list still has this one's row.
  const onSnoozePage = useCallback(() => {
    snoozeChat(chatId);
    if (pinned) return;
    const next = chatBelow(chatId);
    if (next) navigate(chatHref(next), { replace: true });
    else navigate("/chats");
  }, [snoozeChat, chatId, pinned, navigate]);

  // A thread card drills into its thread; a message doesn't drill in at all
  // (Enter opens its media instead, via onOpen).
  const toOf = (it: NavItem) =>
    it.kind === "thread" ? `/threads/${it.t.thread_id}` : null;
  const getCopyText = useCallback(
    (it: NavItem) => it.kind === "msg" ? resolveMentions(it.m.body, names) : null,
    [names]);
  const [reactTarget, setReactTarget] = useState<MessageOut | null>(null);

  // Touch has no hover, so the per-row buttons never appear there. Swipe covers
  // the action each row leads with. Press and hold opens the rest as a sheet.
  const touch = useMediaQuery("(pointer: coarse)") ?? false;
  const [sheet, setSheet] = useState<NavItem | null>(null);
  // The same handlers the buttons and the shortcuts call, so a phone can't end
  // up doing a subtly different thing than the keyboard does.
  const sheetActions = (it: NavItem): SheetAction[] =>
    it.kind === "thread" ? [
      { icon: <IconArchive size={18} />,
        label: it.t.archived ? "Mark thread not done" : "Mark thread done",
        onAct: () => toggleThread.mutate(it.t) },
      { icon: <IconAlarmSnooze size={18} />, label: "Snooze until ~6am",
        onAct: () => snoozeThread(it.t.thread_id) },
      { icon: it.t.muted ? <IconBell size={18} /> : <IconBellOff size={18} />,
        label: it.t.muted ? "Unmute thread" : "Mute thread",
        onAct: () => muteThread(it.t.thread_id) },
    ] : [
      { icon: <IconArrowBackUp size={18} />, label: "Reply",
        onAct: () => send.replyToMsg(it.m) },
      // The hover pencil has no touch equivalent, so the sheet is where editing
      // lives on a phone. Same gate as the button (canEdit).
      ...(canEdit(it.m) ? [{ icon: <IconPencil size={18} />, label: "Edit",
        onAct: () => send.editMsg(it.m) }] : []),
      { icon: isSaved(it.m) ? <IconBookmarkFilled size={18} /> : <IconBookmark size={18} />,
        label: isSaved(it.m) ? "Remove from saved" : "Save",
        onAct: () => toggle(it.m.msg_id, !isSaved(it.m)) },
      // Holding a bubble is what used to start a text selection, so the sheet
      // owes you the one thing that was for.
      ...(it.m.body ? [{ icon: <IconCopy size={18} />, label: "Copy text",
        onAct: () => copyText(resolveMentions(it.m.body, names)) }] : []),
      { icon: <IconArchive size={18} />,
        label: it.m.archived ? "Mark not done" : "Mark done",
        onAct: () => archiveMsg.mutate(it.m) },
    ];
  // Filled by the lightbox while it's mounted, so Enter can open the focused
  // message's photo/video (messages don't drill in, so Enter was a no-op).
  const openMedia = useRef<((msgId: number) => void) | null>(null);
  // One cursor over both kinds of row, so every handler asks what it landed on.
  // The scope follows the row: on a card the action is the thread's, on a bubble
  // it is that message's. A row is always focused here, so `e` always means the
  // row: the whole chat's Done is the header button, and `b` on a bubble widens
  // to the chat itself because a message has no snooze of its own.
  const { focusedIndex, focusEdge, navProps } = useListNav(nav, toOf, {
    storageKey: `chat-messages:${chatId}`,
    chronological: true,
    skipOpenScroll: !!jumpTo,
    getCopyText,
    // Paging older messages in shifts every index by a window, so the cursor
    // has to be anchored to the row itself rather than to its position.
    keyOf: (it: NavItem) =>
      it.kind === "thread" ? `t${it.t.thread_id}` : `m${it.m.msg_id}`,
    // Enter opens the message's media. A message with no media but exactly one
    // link has an obvious thing to open too, and the mouse was the only way to
    // it (feedback #3).
    onOpen: (it: NavItem) => {
      if (it.kind !== "msg") return;
      // A voice message plays where it sits: The lightbox has no audio page
      // (MediaViewer.kindOf), so Enter on one did nothing at all (feedback #1).
      if (toggleAudio(it.m.msg_id)) return;
      if (it.m.is_media) return void openMedia.current?.(it.m.msg_id);
      const url = soleLink(it.m.body);
      if (url) window.open(url, "_blank", "noreferrer");
    },
    onArchive: (it: NavItem) =>
      it.kind === "thread" ? toggleThread.mutate(it.t) : archiveMsg.mutate(it.m),
    // `b` on a card snoozes that thread; anywhere else it is still the chat.
    onSnooze: (it: NavItem) =>
      it.kind === "thread" ? snoozeThread(it.t.thread_id) : onSnoozePage(),
    onSnoozePage,
    onPinPage,
    // Mute has no message-level or chat-level meaning: It is thread-keyed
    // alone, so on a bubble `m` does nothing rather than something wider.
    onMute: (it: NavItem) => { if (it.kind === "thread") muteThread(it.t.thread_id); },
    onSave: (it: NavItem) => { if (it.kind === "msg") toggle(it.m.msg_id, !isSaved(it.m)); },
    // `t`: into the thread. From a card that is the card's own thread; from a
    // bubble it is the thread the message was cut into, card or not, which is
    // the only way into a demoted thread's own view.
    onOpenThread: (it: NavItem) => {
      const id = it.kind === "thread" ? it.t.thread_id : it.m.thread_id;
      if (id != null) navigate(`/threads/${id}`);
    },
    onToggleArchived: toggleArchived,
    onCompose: send.focusComposer,
    onReplyFocused: (it: NavItem) => { if (it.kind === "msg") send.replyToMsg(it.m); },
    // Same gate as the pencil and the sheet: a key that silently 409'd would be
    // worse than one that does nothing.
    onEditFocused: (it: NavItem) => {
      if (it.kind === "msg" && canEdit(it.m)) send.editMsg(it.m);
    },
    onReactFocused: (it: NavItem) => { if (it.kind === "msg") setReactTarget(it.m); },
    upHref: back,
  });

  // Land on the message a search hit (or a deep link) points at: Centred, and
  // flashed so the eye finds it in a wall of text. Runs after paint, and only
  // once per id: `m` stays in the URL so a reload lands in the same place.
  // Once per id, and `jumped` is what enforces that: `messages.length` moves
  // every time a window is paged in, and without the guard every load would
  // yank the view back to the linked message.
  const jumped = useRef<string | null>(null);
  useEffect(() => {
    if (!jumpTo || messages.length === 0 || jumped.current === jumpTo) return;
    const el = document.getElementById(`msg-${jumpTo}`);
    if (!el) {
      // Not on screen because its thread collapsed into a card. The feed can't
      // show it, so follow it into the thread, which renders every message and
      // takes the same `m` to land on this one.
      const m = messages.find((x) => x.msg_id === Number(jumpTo));
      const tid = m?.thread_id;
      if (tid != null && threads.has(tid)) {
        jumped.current = jumpTo;
        navigate(`/threads/${tid}?m=${jumpTo}`);
      }
      return;
    }
    jumped.current = jumpTo;
    el.scrollIntoView({ block: "center" });
    el.animate(
      [{ background: "var(--ut-soft)" }, { background: "transparent" }],
      { duration: 1900, easing: "ease-out" },
    );
  }, [jumpTo, messages.length]);
  // A chat with nothing open is not a place to stand: Leave for the list.
  //
  // Marking the last open thing done empties the feed, and the server then hands
  // back the whole history instead, because a scope with nothing open has no
  // divider to draw (_ScopeState.cutoff is None). So the chat you were clearing
  // refills with everything you just cleared, while the list behind it has
  // already dropped it.
  //
  // `has_open` comes from the server because the messages can't answer it. They
  // arrive flagged `archived`, which is the archive mark alone: snooze the last
  // thread and every message comes back archived=false, so a scan of them reads
  // a cleared chat as wide open. has_open is the predicate the chat list itself
  // ran, so the two can't disagree about whether this chat is done.
  //
  // The test is the state of the loaded chat, NOT "did it go done under me".
  // That earlier form only fired for a chat that was open when you arrived, so
  // it missed how you most often reach a cleared one: Marking its last thread
  // done in the thread view, which lands you back here on a fresh mount
  // (ThreadView archive → navigate(-1)) with nothing open and nothing to show.
  // Muting that last thread arrives the same way.
  //
  // Two ways of standing in a done chat are deliberate, and both say so: The
  // Archived lens IS "show me what I finished with", and `?m=` is a deep link
  // (Saved, Search, an interest hit, a notification) that must land on its
  // message wherever it lives. Everything else bounces.
  //
  // Keyed on the chat the LOADED window belongs to, not on the route param:
  // keepPreviousData means the previous chat's messages are still on screen for
  // a render after you navigate, and judging this chat by those would bounce you
  // straight out of one you opened on purpose.
  //
  // REPLACE, not push: We were never meant to be here, so Back belongs to
  // whatever the chat was opened from. A pushed exit makes Back a trap, landing
  // on the chat that then bounces forward again.
  //
  // With the chat list beside this pane, the bounce lands on the chat that took
  // this one's row, and the keyboard stays in whichever pane it was.
  //
  // A pinned chat stays: The list keeps offering it done or not, so a click on
  // its row must open it, history and all.
  //
  // So does a done chat with an unsent draft (feedback #35). `keptOpen` holds it
  // once the draft is sent or cleared, until you leave or something opens again:
  // My own message doesn't reopen a chat, so the draft alone would throw you out
  // on Enter, or on emptying the box to start over.
  const loaded = head?.chat_id;
  const done = head != null && !head.has_open && !head.pinned;
  const hasDraft = useDraftChats().has(chatId);
  const keptOpen = useRef(false);
  useEffect(() => {
    if (loaded !== chatId) return;
    keptOpen.current = done && (hasDraft || keptOpen.current);
    if (seeArchived || jumpTo || !done || keptOpen.current) return;
    const next = chatBelow(chatId);
    if (next) navigate(chatHref(next), { replace: true, state: KEEP_PANE });
    else navigate(back, { replace: true });
  }, [seeArchived, jumpTo, loaded, chatId, done, hasDraft, navigate, back]);

  // Leaving the result behind: drop `m` so a reload no longer lands there, and
  // with it the bar. `q` stays: The results are still what you came from.
  const clearJump = () => {
    const next = new URLSearchParams(params);
    next.delete("m");
    setParams(next, { replace: true });
  };

  // How far the content above the viewport must end up after older messages are
  // prepended: measured from the BOTTOM, which is the one edge a prepend doesn't
  // move. Set when the fetch starts, applied when the taller feed has laid out.
  const keepFromBottom = useRef<number | null>(null);
  const loadOlder = useCallback(() => {
    const el = scrollRef.current;
    if (el) keepFromBottom.current = el.scrollHeight - el.scrollTop;
    fetchNextPage();
  }, [fetchNextPage, scrollRef]);
  useLayoutEffect(() => {
    const el = scrollRef.current;
    const keep = keepFromBottom.current;
    if (!el || keep == null) return;
    // Twice: Once when the spinner takes up its space, once when the messages
    // replace it. Held until the fetch settles so both are corrected for.
    el.scrollTop = el.scrollHeight - keep;
    if (!isFetchingNextPage) keepFromBottom.current = null;
  }, [scrollRef, isFetchingNextPage, messages.length]);

  // The "Latest" and "Oldest" pills: each only once its end of the feed is
  // genuinely off screen. Measured on the pane, which is the element that
  // actually scrolls (see nav/Pane).
  const [farUp, setFarUp] = useState(false);
  const [farDown, setFarDown] = useState(false);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    setFarUp(el.scrollHeight - el.scrollTop - el.clientHeight > 160);
    setFarDown(el.scrollTop > 160);
    // Only on a real scroll, never on mount: A conversation is at scrollTop 0
    // for the frame before it settles on its newest message, and reading that
    // as "you are at the top" would page into history on every open.
    const sync = () => {
      const fromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
      setFarUp(fromBottom > 160);
      setFarDown(el.scrollTop > 160);
      if (el.scrollTop < LOAD_NEAR && hasNextPage && !isFetchingNextPage) {
        loadOlder();
      }
      // Only reachable from a deep link, which is the one thing that parks the
      // window short of the present. Prepending at the bottom needs no anchor.
      if (fromBottom < LOAD_NEAR && hasPreviousPage && !isFetchingPreviousPage) {
        fetchPreviousPage();
      }
    };
    el.addEventListener("scroll", sync, { passive: true });
    return () => el.removeEventListener("scroll", sync);
  }, [scrollRef, loadOlder, hasNextPage, isFetchingNextPage,
      fetchPreviousPage, hasPreviousPage, isFetchingPreviousPage]);
  // Paging above is driven by scroll events, and collapse can leave a window with
  // nothing to scroll: 100 messages of one busy thread are a single card. A feed
  // that doesn't overflow its pane fires no scroll events, so history would be
  // unreachable rather than merely far away. Pull windows until there IS
  // something to scroll; `hasNextPage` ends it at the start of the chat.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !hasNextPage || isFetchingNextPage) return;
    if (el.scrollHeight <= el.clientHeight) loadOlder();
  }, [scrollRef, rows.length, hasNextPage, isFetchingNextPage, loadOlder]);

  // Both pills take the cursor with them: They are a jump to an end of the
  // conversation, and leaving j/k behind at the message you were reading means
  // the next keypress silently throws the jump away.
  const toLatest = () => focusEdge("last");

  // "Oldest" walks the rest of the history in, a window at a time, and only then
  // scrolls, so it lands on the oldest message the lens still shows rather than
  // on the top of whatever happened to be loaded. Reading what is open forward
  // is the one order the feed can't be opened in: it opens on the newest.
  const [toTop, setToTop] = useState(false);
  useEffect(() => {
    if (!toTop) return;
    if (hasNextPage) {
      if (!isFetchingNextPage) loadOlder();
      return;
    }
    setToTop(false);
    focusEdge("first");
  }, [toTop, hasNextPage, isFetchingNextPage, loadOlder, focusEdge]);
  // Offered only where the walk is short enough to be worth taking, and never
  // while a deep link owns the window: That one is anchored mid-history, so
  // "the top" would be the top of an arbitrary excerpt.
  const canOldest = !seeArchived && !jumpTo
    && (head?.n_msgs ?? 0) <= OLDEST_MAX && (hasNextPage || farDown);

  // "Latest" while a deep link is up doesn't just scroll: the anchor is part of
  // the query key, so dropping it fetches the newest window from scratch. Scroll
  // once THAT has landed (offset 0), not while the old one is still on screen.
  const [toBottom, setToBottom] = useState(false);
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!toBottom || !el || head == null || head.offset !== 0) return;
    setToBottom(false);
    el.scrollTop = el.scrollHeight;
    focusEdge("last");   // the bar's "Latest" is the pill's, cursor included
  }, [toBottom, head, scrollRef, focusEdge]);

  const people = head?.n_members ?? head?.n_participants ?? null;
  const isGroup = chatId.includes("@g.us");
  // What the chat IS, in three numbers. The thread count is the chat's own, not
  // this window's, and counts what is still open: The same thing the cards in
  // the feed are: How much of this chat is still asking for something.
  const openThreads = head?.n_threads ?? 0;
  const sub = [
    head ? `${head.n_msgs.toLocaleString()} message${head.n_msgs === 1 ? "" : "s"}` : null,
    openThreads > 0 ? `${openThreads} open thread${openThreads === 1 ? "" : "s"}` : null,
    isGroup && people != null ? `${people} people` : null,
  ].filter(Boolean).join(" · ");

  const rowActions: RowActions = {
    archiveMsg: archiveMsg.mutate,
    deleteSend: send.deleteSend,
    editMsg: send.editMsg,
    group: isGroup,
    isSaved,
    muteThread,
    navProps,
    openSheet: setSheet,
    react: setReactTarget,
    replyToMsg: send.replyToMsg,
    retrySend: send.retrySend,
    snoozeThread,
    toggleSave: toggle,
    toggleThread: toggleThread.mutate,
    touch,
  };

  return (
    <MediaViewerProvider messages={messages} openRef={openMedia}>
      <div style={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
        {/* Sticky rather than fixed: The pane is the scroller, so the header can
            simply stay at its top and the feed runs under it. The result bar
            rides inside it, because you land mid-history and a bar in the flow
            would be scrolled off before you saw it. */}
        <div
          data-nav-inset="top"
          style={{
            background: "var(--ut-panel)",
            borderBottom: "1px solid var(--ut-line)",
            boxShadow: "var(--ut-shadow-s)",
            position: "sticky", top: 0, zIndex: 5,
          }}
        >
          <Group gap={narrow ? 4 : 10} wrap="nowrap" px={narrow ? 8 : 16} py={8}>
            <ActionIcon
              component={Link} to={back} {...TOOLBAR_BTN}
              aria-label={q ? "Back to results" : "Back to chats"}
            >
              <IconArrowLeft size={18} />
            </ActionIcon>
            {/* No avatar on a phone: Back arrow, avatar, two pills and two icon
                buttons leave ~40px for the title, which truncates every name to
                two letters. The title is the one thing the header owes you, and
                you have just come from the list this avatar is repeated from. */}
            {!narrow && <Avatar id={chatId} name={chatName} size={38} />}
            <div style={{ flex: 1, minWidth: narrow ? 96 : 0 }}>
              <Text fz={16} fw={700} lineClamp={1} style={{ letterSpacing: "-0.02em" }}>
                {chatName}
              </Text>
              <Text fz={12} c="dimmed" lineClamp={1}>{sub}</Text>
            </div>
            {isIndividual && (
              <Pill on={showStatus} onClick={() => setShowStatus(!showStatus)}>
                Status
              </Pill>
            )}
            <Pill
              on={!seeArchived}
              onClick={toggleArchived}
              title="Hide the messages you have already dealt with"
            >
              {/* One word on a phone: The full label crowds the title out of a
                  375px header, and "Open" is the same word the chat list uses. */}
              {narrow ? "Open" : "Open only"}
            </Pill>
            <Tooltip label={pinned ? "Unpin (p)" : "Pin to the top (p)"} openDelay={400}>
              <ActionIcon
                {...TOOLBAR_BTN} aria-label={pinned ? "Unpin chat" : "Pin chat"}
                onClick={onPinPage}
              >
                {pinned ? <IconPinnedOff size={18} /> : <IconPin size={18} />}
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Snooze until ~6am (b)" openDelay={400}>
              <ActionIcon {...TOOLBAR_BTN} aria-label="Snooze chat" onClick={onSnoozePage}>
                <IconAlarmSnooze size={18} />
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Mark chat done" openDelay={400}>
              <ActionIcon
                {...TOOLBAR_BTN} aria-label="Mark chat done"
                onClick={() => archive.mutate()}
              >
                <IconArchive size={18} />
              </ActionIcon>
            </Tooltip>
          </Group>
          {jumpTo && (
            <ResultBar q={q} onLatest={() => { clearJump(); setToBottom(true); }} />
          )}
        </div>

        <div style={{ flex: 1, padding: "12px 12px 4px" }}>
          {/* What "Open only" is withholding, and the way to see it. The count is
              the whole chat's, not this window's: It is the reason the feed
              starts where it starts. */}
          {(head?.n_done ?? 0) > 0 && (
            <Center mb={6}>
              <Button
                size="sm" variant="default" radius="xl"
                leftSection={<IconCheck size={16} />}
                onClick={() => setShowArchived(true)}
              >
                {head!.n_done} earlier message{head!.n_done === 1 ? "" : "s"} done · show
              </Button>
            </Center>
          )}

          {/* Where the loaded window ends and the rest of the chat begins. Only
              while a fetch is in flight: with nothing older there is nothing to
              say, and the top of the feed IS the start of the chat. */}
          {isFetchingNextPage && (
            <Center py="sm"><Loader size="xs" type="dots" /></Center>
          )}

          {isLoading ? (
            <Center mih={240}><Loader /></Center>
          ) : messages.length === 0 ? (
            <Text c="dimmed" ta="center" mt="xl">No messages.</Text>
          ) : (
            <Feed
              act={rowActions} focusedIndex={focusedIndex}
              pendingReactions={send.pendingReactions} rows={rows}
            />
          )}

          {/* The other end, which only a deep link can leave short of the
              present: reading forward out of the linked window. */}
          {isFetchingPreviousPage && (
            <Center py="sm"><Loader size="xs" type="dots" /></Center>
          )}
        </div>

        {/* Where else there is to be, in the order they'd be read: The start of
            what is still open, the oldest thing WhatsApp still calls unread,
            the first message you have not dealt with, and the present. The
            middle two are lines in the feed already; these just take you to
            them. Latest is left out while the result bar is up: that one
            already offers it, and two of the same button on one screen reads as
            two different things. */}
        <Group
          gap={6} wrap="nowrap" justify="flex-end"
          style={{
            position: "sticky", bottom: 76, alignSelf: "flex-end",
            marginRight: 16, zIndex: 6, pointerEvents: "none",
          }}
        >
          {canOldest && (
            <FeedPill
              icon={<IconArrowUp size={14} />}
              loading={toTop}
              onClick={() => setToTop(true)}
            >
              Oldest
            </FeedPill>
          )}
          {hasUnread && (
            <FeedPill
              icon={<IconArrowUp size={14} />}
              onClick={() => scrollToLandmark(UNREAD_ID)}
            >
              New
            </FeedPill>
          )}
          {hasDoneLine && (
            <FeedPill
              icon={<IconArrowUp size={14} />}
              onClick={() => scrollToLandmark(OPEN_ID)}
            >
              Open
            </FeedPill>
          )}
          {farUp && !jumpTo && (
            <FeedPill icon={<IconArrowDown size={14} />} onClick={toLatest}>
              Latest
            </FeedPill>
          )}
        </Group>

        <div
          data-nav-inset="bottom"
          style={{
            background: "var(--ut-panel)",
            borderTop: "1px solid var(--ut-line)",
            padding: "8px 12px",
            position: "sticky", bottom: 0, zIndex: 5,
          }}
        >
          <ScheduledSends chatId={chatId} />
          <Composer
            ref={composerRef}
            chatName={chatName}
            replyTo={send.replyTo}
            editing={send.editing}
            value={send.text}
            onChange={send.setText}
            onSend={send.send}
            // ⌘Enter: Reply, then mark the chat done and drop back to the list.
            onSendArchive={() => { send.send(); archive.mutate(); }}
            onSchedule={send.schedule}
            onClearReply={send.clearReply}
            onCancelEdit={send.cancelEdit}
            attachments={send.attachments}
            people={mentionable ?? []}
            onAttach={send.attachFromFiles}
            onClearAttachment={send.clearAttachment}
            busy={send.busy}
          />
        </div>
      </div>

      {/* Touch's answer to the hover buttons. Rendered once for whichever row
          was held, so the sheet is never more than one thing. */}
      <ActionSheet
        opened={!!sheet}
        onClose={() => setSheet(null)}
        title={!sheet ? ""
          : sheet.kind === "thread"
            ? sheet.t.summary ?? sheet.t.label ?? sheet.t.preview ?? "Thread"
            : resolveMentions(sheet.m.body, names) || "Media"}
        onReact={sheet?.kind === "msg" && sheet.m.reactable
          ? (emoji) => send.react(sheet.m, emoji) : undefined}
        actions={sheet ? sheetActions(sheet) : []}
      />

      <ReactionModal
        target={reactTarget}
        pending={reactTarget ? send.pendingReactions[reactTarget.msg_id] : undefined}
        onClose={() => setReactTarget(null)}
        onToggle={send.toggleReaction}
        onPick={send.react}
      />
    </MediaViewerProvider>
  );
}

// What a feed row can do. One object, so the rows take it whole: The compiler
// keeps it while none of these change, and a row whose own props did not change
// is then not rendered again when the cursor moves.
type RowActions = {
  archiveMsg: (m: MessageOut) => void;
  deleteSend: (m: MessageOut) => void;
  editMsg: (m: MessageOut) => void;
  group: boolean;
  isSaved: (m: MessageOut) => boolean;
  muteThread: (threadId: number) => void;
  navProps: (i: number) => { "data-nav-index": number; onClick: () => void };
  openSheet: (it: NavItem) => void;
  react: (m: MessageOut) => void;
  replyToMsg: (m: MessageOut) => void;
  retrySend: (m: MessageOut) => void;
  snoozeThread: (threadId: number) => void;
  toggleSave: (msgId: number, next: boolean) => void;
  toggleThread: (t: ThreadCard) => void;
  touch: boolean;
};

// The feed's rows, in their own component rather than a `rows.map` in the
// page: React Compiler assumes the call changes `rows`, and with the page's
// hooks between building the list and walking it, it then caches none of it.
function Feed({ act, focusedIndex, pendingReactions, rows }: {
  act: RowActions;
  focusedIndex: number;
  pendingReactions: Record<number, string>;
  rows: Row[];
}) {
  // A fragment, not the bare array: React Compiler only takes a function that
  // returns JSX for a component.
  return <>{rows.map((row) => {
    if (row.kind === "day") return <DayLine key={row.key} label={row.label} />;
    if (row.kind === "unread") {
      return <FeedLine key={row.key} id={UNREAD_ID} label="New" tone="accent" />;
    }
    if (row.kind === "done") {
      return <FeedLine key={row.key} id={OPEN_ID} label="Open" tone="muted" />;
    }
    return (
      <FeedRow
        key={row.key} act={act} focused={row.nav === focusedIndex}
        pendingReaction={row.kind === "msg" ? pendingReactions[row.m.msg_id] : undefined}
        row={row}
      />
    );
  })}</>;
}

// `memo`, because React Compiler caches what a component returns but not each
// element of a `.map`: Without it a j/k renders every row of the feed again.
const FeedRow = memo(function FeedRow({ act, focused, pendingReaction, row }: {
  act: RowActions;
  focused: boolean;
  pendingReaction?: string;
  row: Extract<Row, { kind: "thread" | "msg" }>;
}) {
  const onLongPress = act.touch ? () => act.openSheet(row) : undefined;
  if (row.kind === "thread") {
    return (
      // Swipes match the chat list, since a thread card is the same kind of
      // thing one row down: Right marks it done, left snoozes it.
      <SwipeActions
        enabled={act.touch}
        right={doneSwipe(() => act.toggleThread(row.t))}
        left={snoozeSwipe(() => act.snoozeThread(row.t.thread_id))}
      >
        <ThreadInline
          t={row.t}
          focused={focused}
          onArchive={() => act.toggleThread(row.t)}
          onSnooze={() => act.snoozeThread(row.t.thread_id)}
          onMute={() => act.muteThread(row.t.thread_id)}
          onLongPress={onLongPress}
          {...act.navProps(row.nav)}
        />
      </SwipeActions>
    );
  }
  return (
    // Right marks it done, as everywhere else. Left replies to it, which is the
    // one thing you do to a single message often enough to want a gesture for.
    <SwipeActions
      enabled={act.touch}
      right={doneSwipe(() => act.archiveMsg(row.m))}
      left={replySwipe(() => act.replyToMsg(row.m))}
    >
      <MessageBubble
        m={row.m}
        focused={focused}
        first={row.first}
        group={act.group}
        saved={act.isSaved(row.m)}
        onToggleSave={() => act.toggleSave(row.m.msg_id, !act.isSaved(row.m))}
        onReply={() => act.replyToMsg(row.m)}
        onReact={() => act.react(row.m)}
        onEdit={() => act.editMsg(row.m)}
        onArchive={() => act.archiveMsg(row.m)}
        onReactWith={() => act.react(row.m)}
        onRetry={() => act.retrySend(row.m)}
        onDelete={() => act.deleteSend(row.m)}
        pendingReaction={pendingReaction}
        onLongPress={onLongPress}
        {...act.navProps(row.nav)}
      />
    </SwipeActions>
  );
});

// Why the feed opened in the middle of last March. A `?m=` deep link parks you
// on one message, which without a word for it looks like the chat simply lost
// its place, so the bar names it, and offers the two ways out: The results it
// came from, and the present.
function ResultBar({ q, onLatest }: { q: string; onLatest: () => void }) {
  return (
    <Group gap={8} wrap="nowrap" px="sm" pb={8}>
      <IconSearch size={13} style={{ color: "var(--ut-muted)", flex: "none" }} />
      <Text fz={12} c="dimmed" lineClamp={1} style={{ flex: 1, minWidth: 0 }}>
        {q ? <>Result for “{q}”</> : "Linked message"}
      </Text>
      {q && (
        <Anchor component={Link} to={searchHref(q)} fz={12} fw={600} style={{ flex: "none" }}>
          Results
        </Anchor>
      )}
      <Anchor
        component="button" type="button" fz={12} fw={600}
        onClick={onLatest} style={{ flex: "none" }}
      >
        Latest
      </Anchor>
    </Group>
  );
}

// Scroll one of the feed's landmark lines into the middle of the pane. Centred
// rather than at the top, so the messages on both sides of the border are on
// screen: The border is only interesting next to what it separates.
const scrollToLandmark = (id: string) =>
  document.getElementById(id)?.scrollIntoView({ block: "center", behavior: "smooth" });

// A line across the feed with a word on it. Two of them: WhatsApp's own read
// watermark ("New": Their count, not our Open state, see the design port)
// and the end of what I have already dealt with ("Open"). The second is grey
// and quiet on purpose: it marks a border, it doesn't announce anything.
function FeedLine({ id, label, tone }: {
  id: string;
  label: string;
  tone: "accent" | "muted";
}) {
  const accent = tone === "accent";
  const rule = (
    <div style={{
      background: accent ? "var(--ut-mid)" : "var(--ut-line2)", flex: 1, height: 1.5,
    }} />
  );
  return (
    <Group id={id} gap={12} wrap="nowrap" my={16}>
      {rule}
      <Text
        span
        style={{
          background: accent ? "var(--ut-accent)" : "var(--ut-chip)",
          borderRadius: "var(--mantine-radius-xl)",
          color: accent ? "var(--ut-on-accent)" : "var(--ut-muted)",
          fontSize: 11, fontWeight: 700, padding: "4px 12px",
        }}
      >
        {label}
      </Text>
      {rule}
    </Group>
  );
}

// One mount per chat. The route stays the same from one chat to the next (the
// list beside it, `e` moving on), so without the key the next chat inherits
// this one's page: It skips its own open (newest message, restored cursor),
// keeps the old chat's cursor index and stays at whatever offset the pane
// restores, the top of the loaded window for a chat not seen yet (feedback #23).
export default function ConversationPage() {
  const { chatId } = useParams();
  return <Conversation key={chatId} />;
}

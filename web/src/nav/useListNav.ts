import {
  useCallback, useEffect, useLayoutEffect, useRef, useState,
} from "react";
import { useNavigate, type NavigateFunction } from "react-router-dom";
import { copyText } from "../lib/clipboard";
import { useKeyNav } from "./KeyNav";
import { usePane } from "./Pane";
import { rowIsClear, scrollRowIntoView } from "./scrollRow";

// Keyboard cursor for a single list page. Mirrors ~/Code/news' useFocusedCard
// edge cases, minus impression tracking.
//
// THERE IS ALWAYS A SELECTED ROW, as soon as the list has one. The cursor is
// the reader's place in the view, and a view that opens with nothing selected
// spends the first keypress saying where the place is instead of moving it,
// and leaves every row-scoped action (Enter, e, b, s, r, q) with nothing to act
// on until then. With no cursor in memory a view opens on its most recent item:
// the newest message in a chronological view, the first row of a list, which is
// sorted newest-first everywhere it matters.
//
// The rest:
//   - j/k past either end clamps on the end row and scrolls the pane fully, so
//     what sits beyond the list comes into view (a chat's composer below and
//     its summary above, a list's filters at the top);
//   - if the list shrinks under the cursor (filter/toggle), the index is
//     clamped so it never points past the end.
//   - `G` (moveEnd) skips straight to the last item and scrolls the pane fully.
//
// `items` need not be one kind of thing. The conversation feed passes a union of
// message and thread-card targets in visual order, and its handlers switch on
// the kind, which is how one cursor walks both (the design port, stage 5).
//
// Spread navProps(i) onto each rendered item (adds data-nav-index for
// scroll-into-view). Render the focus ring where focusedIndex === i. toOf(item)
// → route, or null for non-drillable rows.
//
// A route can also be `{ to, state }` when the drill-down carries link state,
// which "up" is, for a page reachable from more than one list (see nav/origin).
//
// WHICH CALLBACKS NEED A STABLE IDENTITY, since the React Compiler is on and a
// `useCallback` in a caller now reads as a claim that one is required:
//   - `toOf` and `opts.onOpen` do NOT. They are only ever read through a ref, so
//     a fresh closure per render costs nothing and changes nothing. Pass them
//     inline.
//   - Every OTHER handler in `opts` DOES, and the register effect below lists
//     them as deps. An unstable one re-registers this list on every render.
//     Wrap those (or let them come from a stable source, like a mutation).
//
// opts.storageKey persists the cursor's index in memory keyed by that string,
// so drilling into an item and coming back restores the same selection instead
// of falling back to the default. Resets on a full reload.
// opts.getCopyText, when given, enables `c` to copy that string for the focused
// item to the clipboard (used by the thread view to copy a message's text).

export type NavTarget = { to: string; state: unknown };
type NavTo = string | NavTarget;

const go = (navigate: NavigateFunction, to: NavTo) =>
  typeof to === "string" ? navigate(to) : navigate(to.to, { state: to.state });

type NavOpts<T> = {
  storageKey?: string;
  // Message views read newest-last (chronological): Open scrolled to the bottom
  // with the cursor on the LAST item, and going down past it scrolls the page
  // fully so the trailing UI (Archive button, composer) is visible. List views
  // (default) open at the top, on the first item.
  chronological?: boolean;
  // Something else owns where this view opens: A `?m=` deep link centring its
  // target. Only suppresses that first scroll to the newest message, and it has
  // to be the hook's to suppress: the scroll runs in a rAF, so it lands after a
  // caller's plain effect and silently wins whenever the page is long enough to
  // actually move.
  skipOpenScroll?: boolean;
  getCopyText?: (item: T) => string | null;
  // Identity for an item, so the cursor survives the list changing under it.
  // The conversation feed pages older messages in at the FRONT, which shifts
  // every index by a whole window: Without this the selection would silently
  // slide a hundred messages back into history. Needs no stable identity.
  keyOf?: (item: T) => string | number;
  // Enter on a row that doesn't drill in (toOf → null): the Snoozed view's
  // per-chat groups expand in place instead of navigating.
  onOpen?: (item: T) => void;
  // `e` archives the focused row (list pages), or acts on the whole page when
  // onArchivePage is given instead (the thread view: `e` archives that thread).
  onArchive?: (item: T) => void;
  onArchivePage?: () => void;
  // `a` toggles the archived view (thread lists that support it).
  onToggleArchived?: () => void;
  // `s` saves/un-saves (bookmarks) the focused message (message lists).
  onSave?: (item: T) => void;
  // `b` snoozes the focused row (list pages), or the whole page when
  // onSnoozePage is given instead (thread/chat views). In the Snoozed view this
  // is wired to unsnooze the focused item. Given BOTH (the conversation feed,
  // where a row may be a thread card), the focused row wins: Same as `e`.
  onSnooze?: (item: T) => void;
  onSnoozePage?: () => void;
  // `m` mutes the focused thread for good (list pages), or the whole page when
  // onMutePage is given instead (the thread view). In the Muted view this is
  // wired to UNmute the focused thread, mirroring how `b` works in Snoozed.
  onMute?: (item: T) => void;
  onMutePage?: () => void;
  // `p` pins or unpins the focused chat (the chat list), or the page's own
  // chat when onPinPage is given instead (the conversation).
  onPin?: (item: T) => void;
  onPinPage?: () => void;
  // `t` opens the thread the focused row belongs to (the conversation feed).
  onOpenThread?: (item: T) => void;
  // `f` flags the page's thread as badly disentangled (thread view). Page-level
  // only: The complaint is about how the messages were cut, not about one of them.
  onFlagPage?: () => void;
  // Send actions in a message view (see docs/wa-send.md): `a` composes a plain
  // reply to the chat (page-level), `r` replies to the focused message, `q`
  // reacts to it.
  onCompose?: () => void;
  onReplyFocused?: (item: T) => void;
  onEditFocused?: (item: T) => void;
  onReactFocused?: (item: T) => void;
  // Parent route for u/Esc "up" navigation (drill-down pages). See KeyNav.
  upHref?: string;
};

// Module-level so it survives page unmount/remount within the SPA session.
const cursorMemory = new Map<string, number>();

// How close to the end still counts as sitting on the newest message: Rounding
// and a stray pixel, not a screenful.
const BOTTOM_SLACK = 8;

// How long a restored cursor keeps the position after the view opens, before the
// reader owns it. Long enough for a page of history and its images to land.
const SETTLE_MS = 1500;

// Where the cursor goes when the row it was on disappears: The nearest of that
// row's old neighbours still in the list, looked for in `step`'s direction and
// then the other way. Positions are worthless here (the list may have moved at
// both ends), so it walks the OLD keys outward from where the row was.
function survivor(
  was: (string | number)[], keys: (string | number)[], at: number, step: number,
): number {
  for (const dir of [step, -step]) {
    for (let i = at + dir; i >= 0 && i < was.length; i += dir) {
      const found = keys.indexOf(was[i]);
      if (found >= 0) return found;
    }
  }
  return -1;
}

export function useListNav<T>(
  items: T[],
  toOf: (item: T) => NavTo | null,
  opts: NavOpts<T> = {},
) {
  const navigate = useNavigate();
  const { register } = useKeyNav();
  // Which column this list is in, and whether it's the one the keyboard drives.
  // Two lists are on screen at once on a wide viewport (see nav/Pane), so
  // neither "the page scrolls" nor "being mounted means being active" holds.
  const { active, scrollRef } = usePane();

  const {
    storageKey, chronological, skipOpenScroll, getCopyText, keyOf, onOpen, onArchive,
    onArchivePage, onToggleArchived, onSave, onSnooze, onSnoozePage, onMute,
    onMutePage, onPin, onPinPage, onOpenThread, onFlagPage, onCompose, onReplyFocused,
    onEditFocused, onReactFocused, upHref,
  } = opts;
  const restored = storageKey ? cursorMemory.get(storageKey) : undefined;
  const [index, setIndex] = useState(restored ?? -1);
  // Whether this view OPENED on a remembered row. It decides how the view
  // scrolls itself on the first frame that has items: Back to that row, or to
  // the newest message, and only the first frame, so it is a ref, not state.
  const wasRestored = useRef(restored != null && restored >= 0);

  const itemsRef = useRef(items);
  itemsRef.current = items;
  const indexRef = useRef(index);
  indexRef.current = index;
  const toOfRef = useRef(toOf);
  toOfRef.current = toOf;
  const getCopyTextRef = useRef(getCopyText);
  getCopyTextRef.current = getCopyText;
  const onOpenRef = useRef(onOpen);
  onOpenRef.current = onOpen;
  const onArchiveRef = useRef(onArchive);
  onArchiveRef.current = onArchive;
  const onArchivePageRef = useRef(onArchivePage);
  onArchivePageRef.current = onArchivePage;
  const onToggleArchivedRef = useRef(onToggleArchived);
  onToggleArchivedRef.current = onToggleArchived;
  const onSaveRef = useRef(onSave);
  onSaveRef.current = onSave;
  const onSnoozeRef = useRef(onSnooze);
  onSnoozeRef.current = onSnooze;
  const onSnoozePageRef = useRef(onSnoozePage);
  onSnoozePageRef.current = onSnoozePage;
  const onMuteRef = useRef(onMute);
  onMuteRef.current = onMute;
  const onMutePageRef = useRef(onMutePage);
  onMutePageRef.current = onMutePage;
  const onPinRef = useRef(onPin);
  onPinRef.current = onPin;
  const onPinPageRef = useRef(onPinPage);
  onPinPageRef.current = onPinPage;
  const onOpenThreadRef = useRef(onOpenThread);
  onOpenThreadRef.current = onOpenThread;
  const onFlagPageRef = useRef(onFlagPage);
  onFlagPageRef.current = onFlagPage;
  const onComposeRef = useRef(onCompose);
  onComposeRef.current = onCompose;
  const onReplyFocusedRef = useRef(onReplyFocused);
  onReplyFocusedRef.current = onReplyFocused;
  const onEditFocusedRef = useRef(onEditFocused);
  onEditFocusedRef.current = onEditFocused;
  const onReactFocusedRef = useRef(onReactFocused);
  onReactFocusedRef.current = onReactFocused;

  const scrollTo = (i: number) => {
    // Defer to after paint so a freshly-revealed row exists in the DOM. Scoped
    // to this pane: The other one has rows numbered from 0 too, and a document-
    // wide lookup would happily scroll the list beside the conversation.
    requestAnimationFrame(() => {
      const root: ParentNode = scrollRef.current ?? document;
      const el = root.querySelector<HTMLElement>(`[data-nav-index="${i}"]`);
      if (el) scrollRowIntoView(el, scrollRef.current);
    });
  };
  // The same row, but centred: For RE-ENTERING a list rather than moving in it.
  // Walking with j/k wants the smallest move that works, so the page holds still
  // under you. Arriving back from a drill-down wants the middle, because you are
  // re-finding your place and what surrounds the row is what says it is the
  // place. Barely on screen is the one spot that looks like having lost it.
  //
  // Synchronous, unlike `scrollTo` above: every caller runs where the row is
  // already in the DOM (a render that has items, or a resize of content that is
  // on screen), and the correction has to land before the next paint: A frame's
  // delay is a frame in which the effect that moved the feed wins.
  const centreOn = (i: number) => {
    const root: ParentNode = scrollRef.current ?? document;
    const row = root.querySelector<HTMLElement>(`[data-nav-index="${i}"]`);
    // Already on screen, so this is not the moment that lost the place: Leave
    // the position alone. A list you left at the top comes back at the top,
    // rather than scrolled so that its third row sits in the middle.
    if (!row || rowIsClear(row, scrollRef.current)) return;
    row.scrollIntoView({ block: "center" });
  };
  // When we last moved the cursor ourselves. `reanchor` reads the DOM, and our
  // own scrolling takes a frame (scrollTo) or a whole animation (scrollEdge) to
  // land, until it does, the row we just moved to still reads as off screen.
  // A held j/k outruns that easily, and without this guard every repeat would
  // re-anchor to the viewport edge and the cursor would crawl instead of walk.
  //
  // Re-anchoring is for a cursor the USER scrolled away from, and that is a
  // cursor which has been sitting still. So a miss hard on the heels of our own
  // move is our own lag, not their scrolling.
  const QUIET_MS = 400;
  const movedAt = useRef(0);

  const scrollEdge = (top: boolean) => {
    movedAt.current = Date.now();
    const el = scrollRef.current;
    if (el) el.scrollTo({ top: top ? 0 : el.scrollHeight, behavior: "smooth" });
    else {
      window.scrollTo({
        top: top ? 0 : document.documentElement.scrollHeight,
        behavior: "smooth",
      });
    }
  };

  const moveTo = (i: number) => {
    movedAt.current = Date.now();
    setIndex(i);
    scrollTo(i);
  };

  // Where j/k should pick up when the cursor has been SCROLLED out of sight.
  // Reading with the scrollbar and then pressing j meant leaping back to
  // wherever the cursor was left, which is a jump, not a step. So carry on from
  // what is actually on screen.
  //
  // Land on the row at the FAR edge of the direction you asked for: K on the
  // topmost row still whole in view, j on the bottommost. The keypress said
  // which way you want to go, so the one after it should already take you there.
  // Landing at the near edge instead spends a screenful of presses walking back
  // across what you just read before anything moves.
  //
  // Only on a keypress. Scrolling never moves the cursor on its own: Reading
  // around and coming back has to leave your place alone, or the place stops
  // being yours.
  //
  // null means "no re-anchor needed": the cursor is still in view, or nothing is
  // (one row taller than the pane), and the ordinary step applies.
  const reanchor = (down: boolean): number | null => {
    if (Date.now() - movedAt.current < QUIET_MS) return null;
    const scroller = scrollRef.current;
    const root: ParentNode = scroller ?? document;
    const cur = root.querySelector<HTMLElement>(
      `[data-nav-index="${indexRef.current}"]`);
    if (cur && rowIsClear(cur, scroller)) return null;
    const rows = [...root.querySelectorAll<HTMLElement>("[data-nav-index]")];
    if (down) rows.reverse();
    for (const el of rows) {
      if (!rowIsClear(el, scroller)) continue;
      const i = Number(el.dataset.navIndex);
      if (Number.isInteger(i)) return i;
    }
    return null;
  };

  const moveFocus = useCallback((delta: number) => {
    const n = itemsRef.current.length;
    if (n === 0) return;

    const anchor = reanchor(delta > 0);
    if (anchor !== null) {
      moveTo(anchor);
      return;
    }

    // The seeding effect below has usually run by now. This is the same default
    // for the beat before it does.
    const from = indexRef.current >= 0
      ? Math.min(indexRef.current, n - 1)
      : (chronological ? n - 1 : 0);
    const target = from + delta;
    // Past the last item: Clamp on it, and scroll the pane fully rather than
    // just to the row, so what sits BELOW the list stops being hidden by the
    // fold, a chat's composer and page actions. Same the other way: above the
    // first row are the thread's summary box and the list's own filters.
    if (target > n - 1) {
      if (chronological) {
        setIndex(n - 1);
        scrollEdge(false);
      } else moveTo(n - 1);
      return;
    }
    if (target < 0) {
      setIndex(0);
      scrollEdge(true);
      return;
    }
    moveTo(target);
  }, [chronological]);

  // `G`: the last row. Scrolls the pane fully rather than just into view, so the
  // trailing UI (composer, page actions) is visible too: The same landing spot
  // as walking off the bottom with j.
  const moveEnd = useCallback(() => {
    const n = itemsRef.current.length;
    if (n === 0) return;
    setIndex(n - 1);
    scrollEdge(false);
  }, []);

  // Either end, cursor and all. What the feed's Oldest/Latest pills move: they
  // take you to an end of the conversation, so the cursor has to come with you,
  // otherwise j/k picks up wherever you were reading before and jumps back there.
  const focusEdge = useCallback((end: "first" | "last") => {
    const n = itemsRef.current.length;
    if (n === 0) return;
    setIndex(end === "last" ? n - 1 : 0);
    scrollEdge(end === "first");
  }, []);

  // Enter and `→` alike: into the focused row. Reports whether it NAVIGATED,
  // which is how the shell knows to hand the keyboard to the pane it opened in.
  // a row that expands in place instead (the Snoozed view's chat groups) leaves
  // the keyboard where it is.
  const openFocused = useCallback(() => {
    const item = itemsRef.current[indexRef.current];
    if (!item) return false;
    const to = toOfRef.current(item);
    if (!to) {
      onOpenRef.current?.(item);
      return false;
    }
    go(navigate, to);
    return true;
  }, [navigate]);

  const copyFocused = useCallback(() => {
    const get = getCopyTextRef.current;
    if (!get) return;
    const item = itemsRef.current[indexRef.current];
    if (!item) return;
    copyText(get(item));
  }, []);

  // `e`: with the cursor on a row that supports per-row archive, archive that
  // row. Otherwise fall back to a page-level archive (the thread view has no
  // per-row archive, so `e` there archives the thread).
  const archiveFocused = useCallback(() => {
    if (onArchiveRef.current) {
      const item = itemsRef.current[indexRef.current];
      if (item) {
        onArchiveRef.current(item);
        return;
      }
    }
    onArchivePageRef.current?.();
  }, []);

  const toggleArchived = useCallback(() => onToggleArchivedRef.current?.(), []);

  // `s`: save/un-save the focused message.
  const saveFocused = useCallback(() => {
    const onSv = onSaveRef.current;
    if (!onSv) return;
    const item = itemsRef.current[indexRef.current];
    if (item) onSv(item);
  }, []);

  // `b` and `m` take the same shape as `e`: the focused row wins, and the
  // page-level action is the fallback for a page that gives only that (the
  // thread view). A per-row handler is free to widen the scope itself: The
  // conversation feed's `b` on a bubble snoozes the whole chat, because a
  // message has no snooze of its own.
  const snoozeFocused = useCallback(() => {
    if (onSnoozeRef.current) {
      const item = itemsRef.current[indexRef.current];
      if (item) {
        onSnoozeRef.current(item);
        return;
      }
    }
    onSnoozePageRef.current?.();
  }, []);

  const muteFocused = useCallback(() => {
    if (onMuteRef.current) {
      const item = itemsRef.current[indexRef.current];
      if (item) {
        onMuteRef.current(item);
        return;
      }
    }
    onMutePageRef.current?.();
  }, []);

  const pinFocused = useCallback(() => {
    if (onPinRef.current) {
      const item = itemsRef.current[indexRef.current];
      if (item) {
        onPinRef.current(item);
        return;
      }
    }
    onPinPageRef.current?.();
  }, []);

  // `t`: open the focused row's thread. Row-scoped only: There is no
  // page-level "the thread", the point is which row you are on.
  const openThreadFocused = useCallback(() => {
    const fn = onOpenThreadRef.current;
    if (!fn) return;
    const item = itemsRef.current[indexRef.current];
    if (item) fn(item);
  }, []);

  // `f`: flag the page's thread (page-level, cursor-independent).
  const flagPage = useCallback(() => onFlagPageRef.current?.(), []);
  // `a`: compose a plain reply to the chat (page-level, cursor-independent).
  const composePage = useCallback(() => onComposeRef.current?.(), []);
  // `r` / `q`: reply to / react to the focused message.
  const replyFocused = useCallback(() => {
    const fn = onReplyFocusedRef.current;
    if (!fn) return;
    const item = itemsRef.current[indexRef.current];
    if (item) fn(item);
  }, []);
  const reactFocused = useCallback(() => {
    const fn = onReactFocusedRef.current;
    if (!fn) return;
    const item = itemsRef.current[indexRef.current];
    if (item) fn(item);
  }, []);
  // `i`: rewrite the focused message.
  const editFocused = useCallback(() => {
    const fn = onEditFocusedRef.current;
    if (!fn) return;
    const item = itemsRef.current[indexRef.current];
    if (item) fn(item);
  }, []);

  // Register this list as the active one while it's the pane that owns the
  // keyboard. The callbacks are stable, so this runs once per mount. The
  // optional actions are only wired up when the caller provided the
  // corresponding handler. Re-running on `active` is what hands the keyboard
  // back to the list pane when the conversation beside it closes: The
  // conversation's cleanup only clears the slot, it can't fill it.
  useEffect(
    () => active ? register({
      moveFocus,
      moveEnd,
      openFocused,
      openThread: onOpenThread ? openThreadFocused : undefined,
      copyFocused: getCopyText ? copyFocused : undefined,
      archiveFocused: onArchive || onArchivePage ? archiveFocused : undefined,
      toggleArchived: onToggleArchived ? toggleArchived : undefined,
      saveFocused: onSave ? saveFocused : undefined,
      snoozeFocused: onSnooze || onSnoozePage ? snoozeFocused : undefined,
      muteFocused: onMute || onMutePage ? muteFocused : undefined,
      pinFocused: onPin || onPinPage ? pinFocused : undefined,
      flagPage: onFlagPage ? flagPage : undefined,
      composePage: onCompose ? composePage : undefined,
      replyFocused: onReplyFocused ? replyFocused : undefined,
      editFocused: onEditFocused ? editFocused : undefined,
      reactFocused: onReactFocused ? reactFocused : undefined,
      upHref,
    }) : undefined,
    [active, register, moveFocus, moveEnd, openFocused, openThreadFocused, copyFocused,
     archiveFocused, toggleArchived, saveFocused, snoozeFocused, muteFocused, pinFocused,
     flagPage, composePage, replyFocused, reactFocused, editFocused, getCopyText, onArchive,
     onArchivePage, onToggleArchived, onSave, onSnooze, onSnoozePage, onMute, onMutePage,
     onPin, onPinPage, onOpenThread,
     onFlagPage, onCompose, onReplyFocused, onEditFocused, onReactFocused, upHref],
  );

  // Persist the cursor so returning to this list restores the selection.
  useEffect(() => {
    if (storageKey && index >= 0) cursorMemory.set(storageKey, index);
  }, [storageKey, index]);

  // Once the list first has items: Bring a restored cursor back into view, or,
  // for a fresh chronological (message) view: Jump to the bottom so it opens on
  // the newest message (WhatsApp-style), not the oldest. A fresh LIST view needs
  // neither: Its default row is the first one, already at the top.
  useEffect(() => {
    if (items.length === 0) return;
    if (wasRestored.current) centreOn(indexRef.current);
    else if (chronological && !skipOpenScroll) {
      requestAnimationFrame(() => {
        const el = scrollRef.current;
        if (el) el.scrollTop = el.scrollHeight;
        else window.scrollTo({ top: document.documentElement.scrollHeight });
      });
    }
    // Run only when the list first has items (restore path), not on every move.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items.length > 0]);

  // That open scroll lands on the first frame the rows exist, and a photo has no
  // reserved box until its bytes arrive (components/messageParts), so the feed
  // keeps growing afterwards and the newest message walks away from the reader.
  // Measured on a 23-message chat: Three photos in the last screenful left the
  // view 1080px short of the bottom, which reads as opening mid-history.
  //
  // So hold the bottom while the content settles under it, and let go the moment
  // the reader scrolls off, which is also what makes an arriving message follow
  // the view down, the way every chat app behaves.
  useEffect(() => {
    const el = scrollRef.current;
    const content = el?.firstElementChild;
    if (!el || !content || !chronological) return;
    // A restored cursor or a `?m=` deep link owns the position instead, so start
    // detached and let the first scroll they cause say where we really are.
    let atBottom = !skipOpenScroll && !wasRestored.current;
    const onScroll = () => {
      atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_SLACK;
    };
    const ro = new ResizeObserver(() => { if (atBottom) el.scrollTop = el.scrollHeight; });
    ro.observe(content);
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      ro.disconnect();
      el.removeEventListener("scroll", onScroll);
    };
  }, [scrollRef, chronological, skipOpenScroll]);

  // The same problem for a RESTORED cursor, and the same answer. Coming back
  // from a drill-down, the row you opened is centred on the first frame it
  // exists, and then the feed keeps growing ABOVE it: The conversation pulls an
  // older window in whenever its top is near, and the prepend anchor that
  // compensates was measured before this scroll ran. The row ends up a screenful
  // away, which reads as the chat having lost your place rather than as having
  // scrolled. So hold it there while the feed settles.
  useEffect(() => {
    if (skipOpenScroll || !wasRestored.current) return;
    const el = scrollRef.current;
    const content = el?.firstElementChild;
    if (!el || !content) return;
    const ro = new ResizeObserver(() => centreOn(indexRef.current));
    ro.observe(content);
    // A hand on the wheel ends it: from there the position is the reader's, and
    // a late-arriving photo must not pull them back to where they came in.
    const release = () => {
      ro.disconnect();
      window.clearTimeout(timer);
      el.removeEventListener("wheel", release);
      el.removeEventListener("touchstart", release);
    };
    const timer = window.setTimeout(release, SETTLE_MS);
    el.addEventListener("wheel", release, { passive: true });
    el.addEventListener("touchstart", release, { passive: true });
    return release;
    // Mount only: this is about how the view OPENS, and `scrollTo` reads the
    // cursor off a ref, so it follows j/k without re-running.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scrollRef, skipOpenScroll]);

  // The cursor always points at a row once there is one to point at: Seed the
  // view's default the first time items arrive, and keep it in-bounds when the
  // list shrinks under it (filter, "show filler"). An empty list drops it, so
  // the next non-empty one starts from the default rather than from an index
  // left over from a different set of rows.
  useEffect(() => {
    const n = items.length;
    if (n === 0) {
      if (index >= 0) setIndex(-1);
    } else if (index < 0) setIndex(chronological ? n - 1 : 0);
    else if (index > n - 1) setIndex(n - 1);
  }, [items.length, index, chronological]);

  // Keep the cursor on the same ITEM when the list moves under it (keyOf only).
  // `anchored` remembers which item the index last pointed at; if the index
  // hasn't moved but the item under it has, the list shifted and we look the
  // remembered one up again. No dep array: `items` is rebuilt every render, so
  // there is nothing stable to compare: The common path is one keyOf call.
  const anchored = useRef<{ index: number; key: string | number | null }>(
    { index: -1, key: null });
  // The keys as they were last time, so a row that VANISHES can still be found
  // among its old neighbours (see below).
  const wasKeys = useRef<(string | number)[]>([]);
  // LAYOUT effect, not a plain one: The render that shifted the list has already
  // drawn the ring at the stale index, and an effect that corrects it after paint
  // shows that wrong row for a frame. Marking a thread done did exactly that,
  // the cursor landed on the right neighbour, then flashed a row or two earlier
  // and snapped back a second later, once per page of the refetch that follows
  // (feedback #1, 2026-08-24). Running before paint makes the correction part of
  // the same commit, so only the corrected row is ever on screen.
  useLayoutEffect(() => {
    if (!keyOf) return;
    const keys = items.map(keyOf);
    const was = wasKeys.current;
    wasKeys.current = keys;
    const keyAt = (i: number) => (i >= 0 && i < keys.length ? keys[i] : null);
    if (index !== anchored.current.index) {
      anchored.current = { index, key: keyAt(index) };  // the cursor moved
      return;
    }
    const { key } = anchored.current;
    // A cursor restored from cursorMemory was placed before the list had items,
    // so it has no key yet: Adopt the row it turned out to be sitting on.
    if (key == null) {
      anchored.current.key = keyAt(index);
      return;
    }
    if (keyAt(index) === key) return;                   // nothing moved
    const found = keys.indexOf(key);
    if (found >= 0) {
      anchored.current.index = found;
      setIndex(found);
      return;
    }
    // The row is GONE (marked done out from under the cursor) and the index
    // it left behind means nothing, because a list can move at BOTH ends in the
    // same beat. The conversation feed pages: Dropping a thread lets the same
    // window reach that many messages further back, so rows arrive at the top
    // while one leaves at the bottom, and the old index ends up pointing a row
    // or two above the one you were expecting. Follow the vanished row's
    // NEIGHBOUR instead: The next one in the direction the view is read, up
    // through a chat's history and down a list, else whatever is left the other
    // way.
    const at = was[anchored.current.index] === key
      ? anchored.current.index : was.indexOf(key);
    const next = at < 0 ? -1 : survivor(was, keys, at, chronological ? -1 : 1);
    if (next < 0) {
      anchored.current.key = keyAt(index);  // nothing left to follow
      return;
    }
    anchored.current = { index: next, key: keys[next] };
    setIndex(next);
  });

  const focusRow = useCallback((i: number) => moveTo(i), []);

  // Clicking a row makes IT the selected item, so returning from the drill-down
  // restores the row you actually opened, not wherever the j/k cursor happened
  // to be. Persist synchronously (not via the effect above): A click on a <Link>
  // navigates away in the same tick, unmounting this list before a state-driven
  // effect could flush, so we write cursorMemory here directly.
  //
  // Stable, because it is in every row's props: A new one each render would
  // render every row of the feed again on each j/k.
  const navProps = useCallback((i: number) => ({
    "data-nav-index": i,
    onClick: () => {
      if (storageKey) cursorMemory.set(storageKey, i);
      setIndex(i);
    },
  }), [storageKey]);

  return {
    focusedIndex: index,
    // Jump to either end, cursor and all (the feed's Oldest/Latest pills).
    focusEdge,
    // Put the cursor on a row the PAGE picked, and scroll it into view. For a
    // selection that arrives from outside the list: The chat list follows
    // whatever chat the other pane opens, so a conversation opened from a
    // notification is also the row ← hands the keyboard back to.
    focusRow,
    // data-nav-index drives scroll-into-view, which clears the pane's sticky
    // chrome (see nav/scrollRow), so neither a cursor move nor a restored
    // selection lands under the header or the composer. onClick syncs the
    // cursor to the clicked row.
    navProps,
  };
}

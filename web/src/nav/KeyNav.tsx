import {
  createContext, useCallback, useContext, useEffect, useRef, useState,
  type ReactNode, type RefObject,
} from "react";
import { useMantineColorScheme } from "@mantine/core";
import { useNavigate } from "react-router-dom";
import { ShortcutsHelp } from "./ShortcutsHelp";
import { undoLast } from "../lib/undo";

// App-wide keyboard navigation, adapted from ~/Code/news' single-feed model to
// this route-based app (list → detail). One global keydown handler lives here.
// The currently-mounted list page registers a small { moveFocus, openFocused }
// interface via useListNav so j / k / Enter act on whatever list is on screen.
//
//   1 / 2 / 3 / 4  switch view: Chats · Interests · Saved · Snoozed (matches
//               the header toggle order; search has its own `/`, not a number)
//   j / k       move focus down / up in the current list (↓/↑ alias them)
//   ← / →       out of / into one level of the drill-down (Chats → Chat →
//               Thread): The SAME two moves as Esc and Enter, so the pairs are
//               interchangeable. On a wide viewport the level above a page is
//               often the list already on screen beside it, and climbing out to
//               that one is a keyboard hand-off rather than a navigation.
//   G           jump to the newest/last row
//   Enter       drill into the focused item (same as →). In a message view,
//               where there is nothing to drill into, open its photo/video
//   t           open the focused row's thread (a message's, or the card's own)
//   c           copy the focused item's text (where the list supports it)
//   e           archive / mark read (thread, or all-unread on a group)
//   a           toggle showing archived items (where the list supports it)
//   o           Open only ⇄ All: The same lens `a` flips on a list, but bound
//               everywhere, since in a message view `a` composes instead
//   s           save / un-save the focused message (message views)
//   b           snooze the focused thread/chat until ~6am (unsnooze in Snoozed)
//   m           mute the focused thread for good (unmute in the Muted view)
//   p           pin / unpin the focused chat, here and on WhatsApp
//   f           flag this thread as badly disentangled (thread view)
//   d           light ⇄ dark (app-global, so it needs no active list)
//   z           undo the last archive/snooze/mute
//   Esc / u     up one level in the drill-down hierarchy (same as ←). Stops at
//               the top-level view (blurs the search box first if it's focused).
//   /           focus the header search box (↓ from it drops into the results)
//   ?           toggle the shortcuts help
//
// Ignores keystrokes while typing in a field or when ⌘/⌃/⌥ is held (so ⌘L, ⌘K
// still work), except Esc, which blurs the field.

type ActiveList = {
  moveFocus: (delta: number) => void;
  // `G`: straight to the last row.
  moveEnd: () => void;
  // Enter / →. Returns whether it NAVIGATED: A row that expands in place
  // instead (the Snoozed view's chat groups) opens nothing in the other pane,
  // so the keyboard must stay on it.
  openFocused: () => boolean;
  // `t`: open the thread the focused row belongs to (the conversation feed,
  // where a row is either a message in a thread or the thread's own card).
  openThread?: () => void;
  copyFocused?: () => void;
  archiveFocused?: () => void;
  toggleArchived?: () => void;
  saveFocused?: () => void;
  snoozeFocused?: () => void;
  // `m` mutes the focused thread (list pages) or the whole page (thread view).
  muteFocused?: () => void;
  // `p` pins the focused chat (the chat list) or the page's chat (conversation).
  pinFocused?: () => void;
  // `f` flags the page's thread as badly disentangled (thread view only).
  flagPage?: () => void;
  // Send actions in message views (docs/wa-send.md): `a` composes a plain reply
  // to the chat, `r` replies to the focused message, `q` reacts to it.
  composePage?: () => void;
  replyFocused?: () => void;
  reactFocused?: () => void;
  // `i`: rewrite the focused message. Only mine, only text, only inside
  // WhatsApp's window (api/client canEdit): The page decides, the same gate the
  // pencil and the action sheet use.
  editFocused?: () => void;
  // The parent route in the drill-down hierarchy (Chats → Chat → Thread). When a
  // drill-down page registers this, u/Esc navigate UP one level here instead of
  // walking raw browser history (which may not correspond to "up").
  upHref?: string;
};

// Which of the two columns the keyboard is in. Lives here rather than in the
// shell because ←/→ move it and the global handler is here. The shell reads it
// back to decide which Pane is `active`.
export type PaneSide = "list" | "main";

// Link state for a navigation the keyboard stays put through. Any other change
// of route puts it in the main pane (see App).
export const KEEP_PANE = { keepPane: true };

export function keepsPane(state: unknown): boolean {
  return (state as { keepPane?: unknown } | null)?.keepPane === true;
}

type KeyNavCtx = {
  register: (l: ActiveList) => () => void;
  searchRef: RefObject<HTMLInputElement>;
  pane: PaneSide;
  setPane: (p: PaneSide) => void;
  // The shell says whether there are two panes to move between at all, and which
  // view's list is in the left one (null while it holds something that is not a
  // view: The chat results for a query). Refs, not state: ←/→ only read them, and
  // re-rendering the whole app to store layout facts the shell already knows
  // would be silly.
  setSplit: (split: boolean) => void;
  setListPath: (path: string | null) => void;
};

const Ctx = createContext<KeyNavCtx | null>(null);

export function useKeyNav(): KeyNavCtx {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useKeyNav must be used within <KeyNavProvider>");
  return ctx;
}

export function KeyNavProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
  const activeRef = useRef<ActiveList | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const [helpOpen, setHelpOpen] = useState(false);
  const [pane, setPane] = useState<PaneSide>("main");
  // Which side the keyboard is on, for the (deps-stable) handler: → does one
  // thing leaving the list and another once it's across.
  const paneRef = useRef<PaneSide>(pane);
  paneRef.current = pane;
  const splitRef = useRef(false);
  const setSplit = useCallback((split: boolean) => { splitRef.current = split; }, []);
  const listPathRef = useRef<string | null>(null);
  const setListPath = useCallback(
    (path: string | null) => { listPathRef.current = path; }, []);
  // Mirror of helpOpen for the (deps-stable) keydown handler, so it can make the
  // rest of the shortcuts inert while the help overlay is up without re-binding.
  const helpOpenRef = useRef(false);
  helpOpenRef.current = helpOpen;
  // `d`. Mantine's toggle already resolves "auto" against the OS, but its
  // identity changes with the computed scheme, so it goes through a ref too.
  const { toggleColorScheme } = useMantineColorScheme();
  const toggleSchemeRef = useRef(toggleColorScheme);
  toggleSchemeRef.current = toggleColorScheme;

  // The mounted list page registers itself. The returned cleanup clears the
  // slot only if it's still the current one (guards against unmount ordering).
  const register = useCallback((l: ActiveList) => {
    activeRef.current = l;
    return () => {
      if (activeRef.current === l) activeRef.current = null;
    };
  }, []);

  // One level IN: Enter and → are the same move, so neither key needs its own
  // rule about what a row does. Opening something puts the keyboard in the pane
  // it opened in, which the route effect in App does too. Doing it here as well
  // covers the case with no navigation to hang it on: → onto the row for the
  // chat that is ALREADY open beside the list.
  const drillIn = useCallback(() => {
    if (activeRef.current?.openFocused()) setPane("main");
  }, []);

  // One level OUT: Esc, u and ← alike. Navigation is purely HIERARCHICAL, not
  // history-based: A drill-down page registers its parent route (upHref) and
  // these climb straight there, so they always walk Chats → Chat → Thread
  // regardless of how the page was reached. A top-level view registers no
  // upHref, and there they simply STOP: It is the top.
  //
  // With both panes on screen, the level above a page is often the list beside
  // it, already showing: "up" is then a keyboard hand-off, and NOT a navigation
  // to /chats, which would only empty the pane you are reading. The test is
  // literally that: Is the parent the list the shell has in the other pane,
  // and NOT the shape of the route: A thread opened from Muted has /muted above
  // it while the list pane still shows Chats, so that one has to navigate or the
  // Muted list becomes unreachable. A page with no parent at all (search hits)
  // has the list beside it as its only way out, so it hands off too.
  //
  // We deliberately do NOT fall back to browser history-back at the top. Climbing
  // via upHref pushes history entries, so a history-back from the top would walk
  // right back INTO the drill-down we just left: The old behavior cycled between
  // the list and the drilled-in view instead of stopping. Hierarchy has no such
  // ambiguity, and it also never risks stepping off the front of our history onto
  // the Google OAuth page (which 404/400s on a bare GET).
  const drillOut = useCallback(() => {
    const up = activeRef.current?.upHref;
    const beside = !up || up === listPathRef.current;
    if (splitRef.current && paneRef.current === "main" && beside) setPane("list");
    else if (up) navigate(up);
  }, [navigate]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      const typing =
        !!t &&
        (t.tagName === "INPUT" ||
          t.tagName === "TEXTAREA" ||
          t.isContentEditable);

      // A Mantine modal (e.g. the reaction picker) is open: Let it own the
      // keyboard. Escape closes it via Mantine (don't also navigate "up"); every
      // other shortcut stays inert so it can't act on the list behind the modal.
      const dialogOpen = !!document.querySelector('[role="dialog"]');

      // Esc works even while typing: Close the help overlay first, else let an
      // open modal handle it, else blur the field so j/k resume, else go back.
      if (e.key === "Escape") {
        if (helpOpenRef.current) {
          e.preventDefault();
          setHelpOpen(false);
        } else if (dialogOpen) {
          // Mantine's own Escape handler closes the modal; don't goBack too.
        } else {
          e.preventDefault();
          if (typing && t) t.blur();
          else drillOut();
        }
        return;
      }

      // ↓ out of the search box and into the results, the way any suggestion
      // list behaves. The results are in the LIST pane (App puts chat results
      // there and keeps the message hits beside them), and typing leaves the
      // keyboard on the main pane, so this hands it over. There is nothing to
      // step onto: A list always has a selected row (useListNav), and this only
      // has to make that row the live one. Search only: the composer's own
      // arrows have to keep moving the caret.
      if (e.key === "ArrowDown" && t && t === searchRef.current) {
        e.preventDefault();
        t.blur();
        setPane("list");
        return;
      }
      if (typing) return;

      // While the help overlay is up, only "?" (toggle it shut) is live; other
      // shortcuts stay inert so they don't act on the list behind the modal.
      if (helpOpenRef.current) {
        if (e.key === "?") {
          e.preventDefault();
          setHelpOpen(false);
        }
        return;
      }
      // Any other modal (the reaction picker) open → keep the list inert.
      if (dialogOpen) return;

      switch (e.key) {
        // Number keys mirror the header view toggle, in the same order. Search
        // isn't a numbered view (it has its own `/`) so there's no gap. (They
        // genuinely match only since Topics went: Interests had no key at all.)
        case "1":
          e.preventDefault();
          navigate("/chats");
          break;
        case "2":
          e.preventDefault();
          navigate("/interests");
          break;
        case "3":
          e.preventDefault();
          navigate("/saved");
          break;
        case "4":
          e.preventDefault();
          navigate("/snoozed");
          break;
        case "/":
          e.preventDefault();
          searchRef.current?.focus();
          searchRef.current?.select();
          break;
        case "?":
          e.preventDefault();
          setHelpOpen((o) => !o);
          break;
        // Arrow keys alias j/k, but only when a list is active (so they still
        // scroll the page normally on list-less routes).
        case "j":
        case "ArrowDown":
          if (activeRef.current) {
            e.preventDefault();
            activeRef.current.moveFocus(1);
          }
          break;
        case "k":
        case "ArrowUp":
          if (activeRef.current) {
            e.preventDefault();
            activeRef.current.moveFocus(-1);
          }
          break;
        // Walk the drill-down sideways, the way the panes are laid out: Exactly
        // what Enter and Esc do, on the keys whose direction says it.
        case "ArrowLeft":
          if (activeRef.current) {
            e.preventDefault();
            drillOut();
          }
          break;
        case "ArrowRight":
          if (activeRef.current) {
            e.preventDefault();
            drillIn();
          }
          break;
        // Shift+g, vim's "end of buffer": the newest message in a conversation,
        // the last row in a list.
        case "G":
          if (activeRef.current) {
            e.preventDefault();
            activeRef.current.moveEnd();
          }
          break;
        case "Enter":
          if (activeRef.current) {
            e.preventDefault();
            drillIn();
          }
          break;
        case "t":
          if (activeRef.current?.openThread) {
            e.preventDefault();
            activeRef.current.openThread();
          }
          break;
        case "c":
          if (activeRef.current?.copyFocused) {
            e.preventDefault();
            activeRef.current.copyFocused();
          }
          break;
        case "e":
          if (activeRef.current?.archiveFocused) {
            e.preventDefault();
            activeRef.current.archiveFocused();
          }
          break;
        case "a":
          // In a message view `a` composes a chat reply; in a thread list it
          // toggles the archived filter (the two never coexist on one page).
          if (activeRef.current?.composePage) {
            e.preventDefault();
            activeRef.current.composePage();
          } else if (activeRef.current?.toggleArchived) {
            e.preventDefault();
            activeRef.current.toggleArchived();
          }
          break;
        case "o":
          // The same lens `a` flips on a list. It needs its own key because in a
          // message view `a` is taken (compose), and that is exactly where the
          // lens matters most: The feed is hiding messages you marked done.
          if (activeRef.current?.toggleArchived) {
            e.preventDefault();
            activeRef.current.toggleArchived();
          }
          break;
        case "d":
          e.preventDefault();
          toggleSchemeRef.current();
          break;
        case "r":
          if (activeRef.current?.replyFocused) {
            e.preventDefault();
            activeRef.current.replyFocused();
          }
          break;
        // vim's insert, and nowhere near the triage keys a slip would reach.
        case "i":
          if (activeRef.current?.editFocused) {
            e.preventDefault();
            activeRef.current.editFocused();
          }
          break;
        case "q":
          if (activeRef.current?.reactFocused) {
            e.preventDefault();
            activeRef.current.reactFocused();
          }
          break;
        case "s":
          if (activeRef.current?.saveFocused) {
            e.preventDefault();
            activeRef.current.saveFocused();
          }
          break;
        case "b":
          if (activeRef.current?.snoozeFocused) {
            e.preventDefault();
            activeRef.current.snoozeFocused();
          }
          break;
        case "m":
          if (activeRef.current?.muteFocused) {
            e.preventDefault();
            activeRef.current.muteFocused();
          }
          break;
        case "p":
          if (activeRef.current?.pinFocused) {
            e.preventDefault();
            activeRef.current.pinFocused();
          }
          break;
        case "f":
          if (activeRef.current?.flagPage) {
            e.preventDefault();
            activeRef.current.flagPage();
          }
          break;
        case "u":
          e.preventDefault();
          drillOut();
          break;
        case "z":
          // Undo the last archive/snooze: Global, independent of the focused
          // list (the item may already have dropped out of view).
          e.preventDefault();
          undoLast();
          break;
        default:
          break;
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navigate, drillIn, drillOut, setPane]);

  return (
    <Ctx.Provider
      value={{ register, searchRef, pane, setPane, setSplit, setListPath }}
    >
      {children}
      <ShortcutsHelp opened={helpOpen} onClose={() => setHelpOpen(false)} />
    </Ctx.Provider>
  );
}

import type { ComponentType } from "react";
import ChatListPage from "../pages/ChatList";
import InterestListPage from "../pages/InterestList";
import SavedPage from "../pages/Saved";
import SnoozedPage from "../pages/Snoozed";
import MutedPage from "../pages/Muted";

// The app's top-level views. Each owns a list, and that list is mounted by the
// SHELL rather than by the router: On a wide screen it has to stay on screen,
// keeping its scroll position, its filters and its j/k cursor, while you drill
// into one of its rows in the other pane. So the router only ever describes the
// MAIN pane, and these paths match with no element of their own.
export type ViewName = "chats" | "interests" | "saved" | "snoozed" | "muted";

type View = {
  path: string;
  list: ComponentType;
  // What the main pane says while this view has nothing open. Snoozed acts on
  // its rows in place, so its copy describes the view rather than inviting a
  // pick that never lands. The rest drill in.
  empty: { title: string; body: string };
};

export const VIEWS: Record<ViewName, View> = {
  chats: {
    path: "/chats", list: ChatListPage,
    empty: { title: "Pick a conversation", body: "walk the list and open one" },
  },
  interests: {
    path: "/interests", list: InterestListPage,
    empty: { title: "Pick an interest", body: "walk the list and open one" },
  },
  saved: {
    path: "/saved", list: SavedPage,
    empty: {
      title: "Saved messages",
      body: "walk them; ↵ opens one where it was said, s un-saves",
    },
  },
  snoozed: {
    path: "/snoozed", list: SnoozedPage,
    empty: {
      title: "Snoozed",
      body: "walk the list; ↵ unfolds a chat, b wakes one",
    },
  },
  // Reached from the overflow menu, not the switcher, but it behaves like any
  // other view: A list of its own that a thread can be opened from.
  muted: {
    path: "/muted", list: MutedPage,
    empty: { title: "Muted threads", body: "walk the list and open one" },
  },
};

export const VIEW_PATHS = Object.values(VIEWS).map((v) => v.path);

/** The view a drill-down opened from `origin` belongs to, for climbing out to
 *  its list. Falls back to Chats, the hierarchy's root, when there is no origin
 *  (a link, or a thread opened from a chat). */
export function viewPathOf(origin: string | null): string {
  return Object.values(VIEWS).find((v) => origin?.startsWith(v.path))?.path
    ?? "/chats";
}

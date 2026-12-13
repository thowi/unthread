import { useLocation } from "react-router-dom";

// Where a page was opened FROM, for the pages that have more than one way in. A
// thread has one parent in the Chats hierarchy, but the Interests feed drills
// straight into it, and climbing out into a chat the reader never visited is the
// wrong "up".
//
// Carried as react-router link state, which the browser stores on the history
// entry: Per-entry like a query param, surviving reload and Back/Forward, but out
// of the URL. NOT read off browser history: That was tried and removed (commit
// 2197bf8): Climbing pushes entries, so a history-back walked straight back into
// the drill-down just left. A link copied elsewhere arrives without an origin and
// falls back to the hierarchy, which is the right answer for a link that has no
// "where I came from".

/** Link state marking a drill-down as opened from `from`. */
export function fromState(from: string): { from: string } {
  return { from };
}

/** Same-origin paths only, so crafted state can't turn "up" into a redirect. */
export function readOrigin(state: unknown): string | null {
  const from = (state as { from?: unknown } | null)?.from;
  return typeof from === "string" && from.startsWith("/") && !from.startsWith("//")
    ? from
    : null;
}

export function useOrigin(): string | null {
  return readOrigin(useLocation().state);
}

import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import type { MessageOut } from "../api/client";

// Optimistic-update helper for triage actions (archive / snooze / unsnooze).
//
// Without this, a mutation waits a full round trip to succeed and THEN a second
// round trip to refetch the list before the item visibly leaves: A noticeable
// lag. Here we edit the cached list in `onMutate` so the change shows instantly,
// keep a snapshot to roll back if the request fails, and reconcile with the
// server in `onSettled`.
//
// Usage inside a useMutation:
//   onMutate: () => optimisticEdit<ChatPage>(qc, ["chats"], drop),
//   onError: (_e, _v, rollback) => rollback?.(),
//   onSettled: () => qc.invalidateQueries({ queryKey: ["chats"] }),

export type Rollback = () => void;

// Apply `edit` to every cached query whose key starts with `keyPrefix`. `edit`
// returns new data, or the SAME reference to skip that cache. Returns a rollback
// that restores every cache it touched. Safe when nothing matches (no-op
// rollback).
export function optimisticEdit<T>(
  qc: QueryClient,
  keyPrefix: readonly unknown[],
  edit: (data: T) => T,
): Rollback {
  const prev: [readonly unknown[], T][] = [];
  for (const [key, data] of qc.getQueriesData<T>({ queryKey: keyPrefix })) {
    if (data == null) continue;
    const next = edit(data);
    if (next !== data) {
      prev.push([key, data]);
      qc.setQueryData(key, next);
    }
  }
  return () => {
    for (const [key, data] of prev) qc.setQueryData(key, data);
  };
}

// The same edit, applied to a message list whichever shape its cache has: The
// thread view holds one page, the conversation feed holds an infinite query's
// pages (it walks back through history a window at a time). Three call sites
// need it: Echo my send, take the echo back if the enqueue failed, drop a
// message I just archived, and none of them should have to know which it got.
//
// `scope: "newest"` means pages[0], which is always the newest window: paging
// into history APPENDS older pages, and paging back towards the present
// prepends newer ones. That is where a message I just sent belongs.
export function editMessages(
  qc: QueryClient,
  keyPrefix: readonly unknown[],
  edit: (messages: MessageOut[]) => MessageOut[],
  scope: "all" | "newest" = "all",
): Rollback {
  type Page = { messages: MessageOut[] };
  return optimisticEdit<Page | InfiniteData<Page>>(qc, keyPrefix, (d) =>
    "pages" in d
      ? {
          ...d,
          pages: d.pages.map((p, i) => scope === "newest" && i > 0
            ? p : { ...p, messages: edit(p.messages) }),
        }
      : { ...d, messages: edit(d.messages) });
}

// Take a thread out of the conversation feed: Its card AND the messages it
// holds, which is what the server does for a thread that has been muted or
// snoozed. Both halves, because a thread under MIN_THREAD_CARD has no card and
// renders as loose bubbles: Dropping the card alone would scatter it rather
// than hide it, and on a long thread would strand its messages uncollapsed.
export function dropThreadFromFeed(qc: QueryClient, threadId: number): Rollback {
  type Page = { messages: MessageOut[]; threads: { thread_id: number }[] };
  const editPage = (p: Page): Page => ({
    ...p,
    messages: p.messages.filter((m) => m.thread_id !== threadId),
    threads: p.threads.filter((t) => t.thread_id !== threadId),
  });
  return optimisticEdit<Page | InfiniteData<Page>>(qc, ["chat-messages"], (d) =>
    "pages" in d ? { ...d, pages: d.pages.map(editPage) } : editPage(d));
}

// Invalidate the given list caches from a mutation's `onSettled`, but ONLY once
// no other mutation is still in flight (isMutating() counts the settling one, so
// 1 == "I'm the last"). This defuses the quick-succession archive race: without
// it, an earlier archive's refetch, which ran before a later archive's
// optimistic drop: Lands afterward and revives the item that was just archived.
// Waiting for the last mutation means a single, fully-consistent refetch.
export function invalidateWhenIdle(
  qc: QueryClient,
  keys: readonly (readonly unknown[])[],
): void {
  if (qc.isMutating() === 1) {
    for (const key of keys) qc.invalidateQueries({ queryKey: key });
  }
}

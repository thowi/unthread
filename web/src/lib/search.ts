import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api } from "../api/client";

// Search is one query in two scopes (the design port, stage 6): The list
// pane shows the chats it matches, the main pane the messages. Both read it from
// the URL rather than from a store, so a result is a link you can send someone.
//
// `q` rides along into a chat you open from a hit, which is what keeps the
// results in the list pane while you read one. It is therefore NOT a marker of
// "you are on /search": Anything asking "is a query up" asks this.

export function useSearchQuery(): string {
  return (useSearchParams()[0].get("q") ?? "").trim();
}

/** Where the search bar sends a query: Hits in both panes. */
export function searchHref(q: string): string {
  return `/search?q=${encodeURIComponent(q)}`;
}

/** A hit's destination: The message in its own conversation, centred and
 *  flashed there by the `?m=` handler.
 *
 *  `all` opens the chat whole. A chat picked by NAME can be one where everything
 *  is already done, and a conversation with nothing open bounces you back out,
 *  so without it the result opened and closed again (feedback #4). A hit on a
 *  MESSAGE needs nothing: Its `?m=` already says the arrival was deliberate. */
export function hitHref(
  chatId: string, msgId: number | null, q: string, all = false,
): string {
  const p = new URLSearchParams();
  if (msgId != null) p.set("m", String(msgId));
  if (q) p.set("q", q);
  if (all) p.set("all", "1");
  const s = p.toString();
  return `/chats/${encodeURIComponent(chatId)}${s ? `?${s}` : ""}`;
}

/** One search, asked twice (server.search_messages). The fast answer is words
 *  and meaning merged, and shows at once. The re-ranked one reads those with a
 *  model, drops the near misses, and replaces it when it lands. Both panes call
 *  this with the same query, so they share the two requests rather than each
 *  paying for their own. */
export function useSearch(q: string) {
  const enabled = q.trim().length > 0;
  const fast = useQuery({
    queryKey: ["search", q, false],
    queryFn: () => api.search(q, false),
    enabled,
    placeholderData: keepPreviousData,
  });
  const ranked = useQuery({
    queryKey: ["search", q, true],
    queryFn: () => api.search(q, true),
    enabled,
    staleTime: Infinity,
  });
  return {
    page: ranked.data ?? fast.data,
    refining: !ranked.data && ranked.isFetching,
    loading: fast.isLoading || ranked.isLoading,
    error: fast.isError && !ranked.data ? (fast.error as Error) : null,
  };
}

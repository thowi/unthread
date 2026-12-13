import { useLocation } from "react-router-dom";

/** The chat the main pane is showing, or null. The lists that offer chats are
 *  mounted by the shell rather than by /chats/:chatId (see nav/views), so there
 *  are no route params there to read it from. */
export function useOpenChatId(): string | null {
  const id = useLocation().pathname.match(/^\/chats\/([^/]+)/)?.[1];
  return id ? decodeURIComponent(id) : null;
}

export function chatHref(chatId: string): string {
  return `/chats/${encodeURIComponent(chatId)}`;
}

// The chat list's rows as it last drew them, while it is on screen. Empty
// otherwise: Beside a list of anything else, "the next chat" means nothing.
let rows: readonly string[] = [];
// The rows the last time they held the open chat. A chat can drop out of the
// list before its pane learns it is done (a refetch lands first), and these
// still say where it was.
let held: { chatId: string | null; rows: readonly string[] } =
  { chatId: null, rows: [] };

/** Publish the chat list's rows. Returns the cleanup for when it unmounts. */
export function showChatRows(
  ids: readonly string[], openChatId: string | null,
): () => void {
  rows = ids;
  if (openChatId && ids.includes(openChatId)) held = { chatId: openChatId, rows: ids };
  return () => { if (rows === ids) rows = []; };
}

/** The chat that takes `chatId`'s row when it leaves the list: The one below
 *  it, or above it at the bottom. Null when the list is not on screen. */
export function chatBelow(chatId: string): string | null {
  const was = rows.includes(chatId) ? rows
    : held.chatId === chatId ? held.rows : null;
  const i = was?.indexOf(chatId) ?? -1;
  if (!was || i < 0) return null;
  const listed = (id: string) => id !== chatId && rows.includes(id);
  return was.slice(i + 1).find(listed)
    ?? was.slice(0, i).reverse().find(listed) ?? null;
}

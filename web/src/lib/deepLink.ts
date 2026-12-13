// Where a single message lives, for the lists that stand outside a conversation
// and point back into one: Search hits, interest hits, saved messages, a browser
// notification.
//
// Two destinations, because a message has two homes. In a threaded chat its own
// bubble is not in the feed at all: The feed shows the thread's CARD and the
// messages are behind it, so a `?m=` at the chat would land on a card standing
// in front of what you asked for. The thread view renders every message and
// takes the same `?m=`, so that is where a threaded message is addressed.
//
// Both ends already knew how to receive this: Conversation and ThreadView each
// centre and flash `?m=` on arrival. What was missing was anywhere but search
// sending it: Interests dropped the message id, and Saved didn't link to the
// message at all.

type Located = {
  chat_id: string;
  thread_id?: number | null;
  msg_id: number;
};

/** The route that lands ON `m`, with the feed positioned around it. `extra`
 *  rides along as query params (search carries its `q` this way). */
export function messageHref(m: Located, extra?: Record<string, string>): string {
  const p = new URLSearchParams({ m: String(m.msg_id), ...extra });
  return m.thread_id != null
    ? `/threads/${m.thread_id}?${p}`
    : `/chats/${encodeURIComponent(m.chat_id)}?${p}`;
}

// Thin typed fetch layer. The types below mirror the FastAPI Pydantic models in
// api/models.py. For a fully generated client run `npm run gen` (openapi-
// typescript against the running server) and swap these for the generated types.

// The subset of /api/stats the footer line renders.
export interface Stats {
  messages: number;
  chats: number;
  threads: number;
  in_scope_chats: number;
}

// An AI account without credits, and what stops until it is topped up.
export interface AiOutage {
  features: string[];
  provider: "anthropic" | "gemini" | "openai";
  since: number; // unix seconds
}

// Whether WhatsApp messages can flow (server.py /api/bridge/status). `reason`
// says what broke: The bridge stopped polling, or it lost WhatsApp. `since` is
// its last sign of life, unix seconds.
export interface BridgeStatus {
  ai_outages: AiOutage[];
  ok: boolean;
  reason: "bridge" | "whatsapp" | null;
  since: number | null;
}

// Badge counts for the view switcher: Chats is what the DEFAULT list shows
// (nothing archived or snoozed), Saved/Snoozed are plain totals.
export interface Counts {
  chats: number;
  interests: number; // interests with something waiting, NOT a hit count
  saved: number;
  snoozed: number;
  muted: number;   // muted threads, a menu entry, not a switcher tab
}

// One person behind a reaction pill. `id` is a bare LID or phone, resolved to a
// name the same way a sender is (lib/contacts). It is null for a reaction that
// came off a phone backup: That road records no reactor at all.
// One name the @-picker can offer. `id` is the bare LID or phone, which is what
// goes into the message text.
export interface ChatPerson {
  id: string;
  name: string;
}

export interface ReactionActor {
  id: string | null;
  me: boolean;
}

export interface ReactionOut {
  actors: ReactionActor[];  // who they were, where that is recorded
  emoji: string;
  count: number;          // how many people reacted with this emoji
  mine: boolean;          // one of them is me. Only reactions the bridge saw live
                          // know this, so false means "not known to be mine"
}

export interface MessageOut {
  msg_id: number;
  chat_id: string;
  thread_id: number | null; // the conversation disentanglement put it in, what
                            // the chat feed hangs its thread cards off
  chat_name: string | null;
  sender: string | null;
  from_me: boolean;
  ts: number;
  body: string | null;
  is_media: boolean;
  mime: string | null;
  media_kind: string | null; // our noun for the attachment (image/video/audio/…).
                          // The only hint for media we never got bytes for
  media_removed: boolean;
  media_pending: boolean; // media synced as metadata only (WhatsApp Web), bytes
                          // arrive with the next full phone backup
  media_missing: boolean; // the backup described the media but had no file (old
                          // attachments are purged from the phone): Never arrives
  archived: boolean;      // marked done. Only ever true with the archived lens
                          // on: The default lens doesn't return these rows.
  saved: boolean;         // user-bookmarked → appears in the Saved view
  is_status: boolean;     // a WhatsApp status update (interleaved on request)
  reactable: boolean;     // full stanza id recovered → native reply/react can
                          // target it (else r falls back to a quoted plain send)
  stanza_id?: string | null; // WhatsApp's own id: How a send finds its real row
  reactions: ReactionOut[]; // emoji reactions (from the phone backup), emoji + count
  // Reply/quote (set when this message replies to another): Parent msg_id when
  // archived (→ jump-to), sender/body for the quoted preview (body falls back
  // to WhatsApp's stored snippet; a media-only parent has no body).
  reply_to_id: number | null;
  reply_sender: string | null;
  reply_from_me: boolean | null;
  reply_body: string | null;
  reply_is_media: boolean;
  // Outbound state for my own messages: WhatsApp's ✓✓ ticks, from the delivery/
  // read receipts the bridge captures live. null means we have no receipt
  // knowledge (an incoming message, or one sent before the bridge was capturing),
  // and the UI shows no ticks rather than claiming it went undelivered.
  // "pending" is client-only: the optimistic bubble for a send still in the queue.
  // So is "failed": That bubble, when the server never took the send (useSend).
  status: MessageStatus | null;
  delivered_count: number;  // distinct recipients who got it
  read_count: number;       // distinct recipients who opened it
  n_recipients: number;     // what those count against (group size - me, 1 for a
                            // 1:1, 0 = unknown)
  // A voice message read instead of listened to (transcribe_voice.py). Null when
  // it has not been transcribed, or the model refused it. transcript_summary is
  // null under the word floor: A short message is its own summary.
  transcript?: string | null;
  transcript_lang?: string | null;
  transcript_words?: number;
  transcript_summary?: string | null;
  // What an image shows and the text on it (describe_images.py). Null when it
  // has not been described.
  image_description?: string | null;
  image_text?: string | null;
  // Client-only, like the "pending" status above: an object URL for a picture
  // pasted into the composer and not yet round-tripped through WhatsApp. The
  // server has no bytes to serve for it yet, so the optimistic bubble shows the
  // ones already in the browser (lib/media.mediaSrc).
  local_url?: string;
  // Client-only: Why a "failed" send was refused, in the server's words.
  send_error?: string;
}

export type MessageStatus = "pending" | "failed" | "sent" | "delivered" | "read";

export type SearchSort = "relevance" | "recent";

export interface ChatCard {
  chat_id: string;
  name: string | null;
  n_participants: number | null; // distinct-speaker proxy. Over-counts
  n_members: number | null;      // true current group size (roster). Prefer this
  n_threads: number; // unread threads (threaded chats only)
  n_open: number;   // unread messages, the un-threaded chat's n_threads
  n_unread: number; // WhatsApp-native unread messages in the chat (snapshot)
  n_msgs: number | null;
  // The newest message the chat's own view will show, NOT the newest there is:
  // a chat hides what you marked done while anything is still open, so a row
  // dated off the raw newest advertises a message the drill-down then refuses.
  last_ts: number | null;
  // What the chat list sorts by: last_ts, or when the chat woke from a snooze if
  // that is later. Only /api/chats fills it.
  sort_ts: number | null;
  threaded: boolean; // in-scope: Drills into threads. else → raw messages view.
  archived: boolean; // chat-level archived (un-threaded chats)
  snoozed: boolean;  // chat-level snoozed (un-threaded chats) → in the Snoozed view
  snooze_until: number | null; // epoch the snooze runs until (when snoozed)
  // That same message, for the row's preview line. A null `preview` means it is
  // media (a visible message is text or media, never neither).
  preview: string | null;
  preview_sender: string | null;
  preview_from_me: boolean;
  pinned: boolean; // tops the list and stays on it under every lens
}

export interface ChatPage {
  chats: ChatCard[];
  total: number;
}

// Raw chronological messages for an un-threaded (out-of-scope) chat.
export interface ChatMessages {
  chat_id: string;
  chat_name: string | null;
  n_msgs: number; // total visible messages (may exceed messages.length)
  n_members: number | null;      // true group size (roster), drill-down header
  n_participants: number | null; // distinct-speaker proxy fallback
  threaded: boolean;
  n_done: number;   // messages the archive lens is withholding (0 when it isn't)
  n_threads: number; // open threads in the whole chat (0 when un-threaded)
  // Is anything in this chat still to deal with? The server's own list
  // predicate, and NOT derivable from `messages`: a snoozed message arrives
  // with archived=false, and a chat with nothing open is served whole.
  has_open: boolean;
  // A pinned chat stays on the list when done, so its view stays put too.
  pinned: boolean;
  first_unread_id: number | null; // oldest still-unread on WhatsApp → "N new" line
  offset: number;   // where this window starts, counting back from the newest
                    // message. The paging cursor: Older is offset + limit.
  messages: MessageOut[];
  threads: ThreadCard[]; // cards for the threads `messages` belong to, by thread_id
}

// The user's saved/bookmarked messages, newest-saved first.
export interface SavedPage {
  messages: MessageOut[];
  total: number;
}

// One thing worth interrupting for. The server decides WHICH arrivals qualify
// (see server._notify_worthy). The client only decides whether to show them.
export interface NotifyItem {
  kind: "message" | "reaction";
  msg_id: number;
  chat_id: string;
  chat_name: string | null;
  thread_id: number | null;
  // Who to name first: the message's author, or a reaction's reactor. Null in a
  // 1:1, where the chat title is already them, and null for a reaction from a
  // phone backup, which records no reactor at all.
  sender: string | null;
  body: string | null;
  emoji: string | null;   // reactions only
  // What to call an attachment with no caption, so it doesn't notify as a blank
  // line. media_duration is seconds, and only the live bridge path sets it.
  media_kind: string | null;
  media_duration: number | null;
  ts: number;
}
export interface NotifyPage {
  items: NotifyItem[];
  now: number;            // the server's clock, to send back as the next `since`
}

// What a device should still be showing, after a triage gesture dealt with some
// of it somewhere else. `since` bounds it: An older notification is left alone,
// because the server can't tell "dealt with" from "before my window".
export interface NotifyClear {
  since: number;
  msg_ids: number[];
  chat_ids: string[];
}

// Everything currently snoozed (the "Snoozed" view): whole un-threaded chats and
// individual threads, each carrying its snooze_until wake time.
export interface SnoozedPage {
  chats: ChatCard[];
  threads: ThreadCard[];
}

// The wake time for a snooze: the next local 06:00 (today if it's still before
// 6am, else tomorrow). Computed client-side so it honours the user's timezone,
// not the server's; a new message wakes the item earlier regardless. Epoch secs.
export function nextSixAm(from: Date = new Date()): number {
  const t = new Date(from);
  t.setHours(6, 0, 0, 0);
  if (t <= from) t.setDate(t.getDate() + 1);
  return Math.floor(t.getTime() / 1000);
}

export interface ThreadCard {
  thread_id: number;
  chat_id: string;
  chat_name: string | null;
  label: string | null;
  summary: string | null;
  start_ts: number | null;
  end_ts: number | null;
  n_msgs: number;   // visible messages the current view shows, not the whole thread
  n_done: number;   // the ones it is withholding, so n_msgs + n_done is the
                    // thread's real size. 0 outside the conversation feed.
  n_senders: number; // counted over the shown ones, as are top_senders
  n_unread: number; // WhatsApp-native unread messages in this thread (snapshot)
  top_senders: string[];   // me first, then address book, then most-active-first
  vip_senders: string[];   // which of top_senders to highlight (me, address book)
  // Someone in my phone address book speaks in it. Only the conversation feed's
  // cards carry it: The other thread lists leave it false.
  vip: boolean;
  preview: string | null;
  archived: boolean;
  snooze_until: number | null; // set only on cards from the Snoozed view
  muted: boolean;              // set only on cards from the Muted view
}

// A flat list of thread cards: The Muted view, the one place threads are still
// listed away from the chat they belong to.
export interface ThreadPage {
  threads: ThreadCard[];
  total: number;
}

export interface QaTurn {
  answer: string;
  question: string;
}

export interface ThreadDetail {
  thread_id: number;
  chat_id: string;
  chat_name: string | null;
  label: string | null;
  summary: string | null;
  summary_long: string | null;
  start_ts: number | null;
  end_ts: number | null;
  n_msgs: number;
  archived: boolean;
  muted: boolean;                    // drives the Mute / Unmute button
  archived_cutoff_ts: number | null; // resurfaced-from-archive watermark
  messages: MessageOut[];
}

export interface InterestCard {
  interest_id: number;
  // Generated from the prose, never typed. Null when the naming call could not
  // run: The card drops its title line and shows the description alone.
  label: string | null;
  description: string | null;
  subscribed: boolean;
  n_hits: number;          // accepted, not archived/snoozed
  last_ts: number | null;  // newest accepted hit, and what the list sorts on
  judging: boolean;        // first pass in flight. n_hits is still filling in
  // Term expansion came back empty, so this searches for nothing. An empty feed
  // is then a fault rather than an answer, and rewording is the wrong advice.
  expand_failed: boolean;
}

export interface InterestPage {
  interests: InterestCard[];
  total: number;
  // Candidates from the nightly clustering, shown as a tier below the tracked
  // ones. `total` stays the count of what I actually track.
  suggestions: InterestCard[];
}

// A run of accepted messages in one chat, with its surrounding context. The
// judge votes per message, but a bare "yes, still free" is unreadable alone, so
// a card carries the neighbours and `match_ids` says which of them matched.
// Consecutive matches collapse into ONE card.
export interface HitCard {
  chat_id: string;
  chat_name: string | null;
  thread_id: number | null;   // a thread to open only exists for threaded chats
  ts: number;
  match_ids: number[];
  reason: string | null;      // judge's one-liner
  relevant: boolean | null;   // my own label, once given
  feedback_reason: string | null;  // ...and my words on why, if I gave any
  messages: MessageOut[];
}

export interface InterestDetail {
  interest_id: number;
  label: string | null;    // see InterestCard.label
  description: string | null;
  subscribed: boolean;
  version: number;
  n_hits: number;
  // Accepted hits triage is hiding, regardless of the toggle. An interest can
  // have found plenty and still show an empty feed, and only this tells that
  // apart from having found nothing.
  n_archived: number;
  judging: boolean;
  expand_failed: boolean;  // see InterestCard.expand_failed
  cards: HitCard[];
  // A suggestion: the feed below is a sample of the newest `preview_cap`
  // candidates, not a full pass. Say so rather than let the count read as final.
  preview: boolean;
  preview_cap: number;
}

// Debug only. `only` is the accepts no other term catches and `cost` the
// messages no other term put in front of the judge: What dropping this term
// would give up, and what it would save.
export interface InterestTerm {
  term: string;
  judged: number;
  accepted: number;
  only: number;
  cost: number;
}

// One message of a hit's excerpt. `body` carries `[...]` around the query's
// words, which <Snippet> highlights.
export interface SearchLine {
  msg_id: number;
  sender: string | null;
  from_me: boolean;
  ts: number;
  body: string;
}

// A passage that matches, opened at its best message.
export interface SearchHit {
  chat_id: string;
  chat_name: string | null;
  msg_id: number;
  ts: number;
  lines: SearchLine[];
}

// A message an answer rests on: `[n]` in the answer is the n-th citation.
export interface AskCitation {
  chat_id: string;
  chat_name: string | null;
  msg_id: number;
  snippet: string | null;
  thread_id: number | null;
  ts: number;
}

export interface AskAnswer {
  answer: string;
  citations: AskCitation[];
  queries: string[];
  timings_ms: Record<string, number>;
}

export interface SearchPage {
  hits: SearchHit[];
  // False for the fast merged order, true once a model has re-ranked it.
  reranked: boolean;
}

// A group reached through a PERSON: Someone whose name matches has posted in it.
// Participation, not membership: See server.search_people.
export interface PersonHit {
  chat_id: string;
  chat_name: string | null;
  people: string;      // the matching participants, comma-joined
  msg_id: number;
  ts: number;
  n: number;
}

export interface PersonHitPage {
  groups: PersonHit[];
}

// Live state of the bridge's QR device-linking flow, relayed from its localhost
// status endpoint (see /api/pair/status). `running` is false when the bridge is
// already linked (capturing) or not up. Otherwise the fields below track the
// rotating QR. `qr` is a data: URI, so there's no separate image request.
export interface PairStatus {
  running: boolean;
  qr?: string;
  expires_in?: number;
  paired?: boolean;
  paired_as?: string;
  failed?: string;
}

// The WhatsApp exporter stores hard line breaks as literal <br> in message text.
// Render them as newlines instead of showing the tag.
export function cleanBody(s: string | null | undefined): string {
  return (s ?? "").replace(/<br\s*\/?>/gi, "\n");
}

// --- Auth ------------------------------------------------------------------
// On the VPS the API is walled behind an operator-only Google login (see
// auth/). Any 401 (not logged in, or the session expired) bounces the browser
// through Google sign-in and back. Locally (wall off) the API never 401s, so
// none of this fires. The `authorize` endpoint returns JSON with the Google
// consent URL rather than redirecting, so we fetch it then navigate.
let loginInFlight = false;
async function startGoogleLogin(): Promise<void> {
  if (loginInFlight) return;
  loginInFlight = true;
  try {
    const r = await fetch("/auth/google/authorize");
    if (!r.ok) throw new Error(`authorize failed: ${r.status}`);
    const j = (await r.json()) as { authorization_url?: string };
    if (j.authorization_url) window.location.href = j.authorization_url;
  } catch {
    loginInFlight = false; // let a later call retry
  }
}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(path);
  if (res.status === 401) {
    void startGoogleLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json() as Promise<T>;
}

async function send<T>(path: string, method: "POST" | "DELETE"): Promise<T> {
  const res = await fetch(path, { method });
  if (res.status === 401) {
    void startGoogleLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json() as Promise<T>;
}

// POST/PATCH with a JSON body (for endpoints that take a desired-state payload).
async function sendJson<T>(
  path: string, body: unknown, method: "POST" | "PATCH" | "DELETE" = "POST",
): Promise<T> {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    void startGoogleLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json() as Promise<T>;
}

// Multipart POST, for the one endpoint that carries bytes. No Content-Type
// header: The browser has to set it itself so the multipart boundary matches.
async function sendForm<T>(path: string, body: FormData): Promise<T> {
  const res = await fetch(path, { method: "POST", body });
  if (res.status === 401) {
    void startGoogleLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok) {
    // These refusals are ones the composer can act on (too big, wrong type) so
    // the server's own words are worth more here than the status line.
    const detail = await res.json().then((j) => j?.detail).catch(() => null);
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

// POST /api/ask streams server-sent events: Text deltas as the answer is
// written, then the checked answer. EventSource can only GET, so read the body.
async function askStream(
  body: unknown, onText: (text: string) => void,
): Promise<AskAnswer> {
  const res = await fetch("/api/ask", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    void startGoogleLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok || !res.body) throw new Error(`${res.status} ${res.statusText}`);
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) throw new Error("the answer stream ended early");
    buf += value;
    let end;
    while ((end = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, end);
      buf = buf.slice(end + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = JSON.parse(/^data: (.*)$/m.exec(block)?.[1] ?? "null");
      if (event === "delta") onText(data.text);
      else if (event === "done") return data as AskAnswer;
      else if (event === "error") throw new Error(data.detail);
    }
  }
}

export const api = {
  stats: () => get<Stats>("/api/stats"),
  bridgeStatus: () => get<BridgeStatus>("/api/bridge/status"),
  // Item counts for the view switcher's badges (["counts"] cache).
  counts: () => get<Counts>("/api/counts"),
  chats: (unread = false) =>
    get<ChatPage>(`/api/chats${unread ? "?unread=1" : ""}`),
  // `includeArchived` reveals the full history of a resurfaced archived thread.
  // `at` is a message to render even if the lens would hide it: A deep link
  // onto something since marked done, which would otherwise land on nothing.
  thread: (id: number, includeArchived = false, at?: number | null) => {
    const p = new URLSearchParams();
    if (includeArchived) p.set("include_archived", "1");
    if (at != null) p.set("at", String(at));
    const s = p.toString();
    return get<ThreadDetail>(`/api/threads/${id}${s ? `?${s}` : ""}`);
  },
  // One window of a chat, chronological. `offset` counts back from the newest
  // message, so paging into history means asking for offset + limit; `at`
  // centres the window on a msg_id instead (a deep link into deep history) and
  // the response says which offset that turned out to be.
  // `includeStatus` interleaves the contact's status updates (1:1 chats);
  // `includeArchived` reveals the full history of a resurfaced archived chat.
  chatMessages: (chatId: string, o: {
    limit?: number; offset?: number; at?: number | null;
    includeStatus?: boolean; includeArchived?: boolean;
  } = {}) => {
    const p = new URLSearchParams({ limit: String(o.limit ?? 500) });
    if (o.offset) p.set("offset", String(o.offset));
    if (o.at != null) p.set("at", String(o.at));
    if (o.includeStatus) p.set("include_status", "1");
    if (o.includeArchived) p.set("include_archived", "1");
    return get<ChatMessages>(
      `/api/chats/${encodeURIComponent(chatId)}/messages?${p.toString()}`);
  },
  // Interests: A saved query over the WHOLE archive, not just the threaded 13%.
  interests: (archived = false) =>
    get<InterestPage>(`/api/interests${archived ? "?archived=1" : ""}`),
  interest: (id: number, archived = false) =>
    get<InterestDetail>(`/api/interests/${id}${archived ? "?archived=1" : ""}`),
  // One field: The prose the judge reads. The list title is derived from it.
  createInterest: (description: string) =>
    sendJson<InterestCard>("/api/interests", { description }),
  // Also one field: A rewording re-derives the title, since the title describes
  // the prose and there is no typed one to preserve.
  updateInterest: (id: number, description: string) =>
    sendJson<InterestCard>(`/api/interests/${id}`, { description }, "PATCH"),
  deleteInterest: (id: number) =>
    send<{ deleted: number }>(`/api/interests/${id}`, "DELETE"),
  // Take up a suggestion. Deliberately NOT updateInterest: PATCH bumps the
  // interest's version whenever the prose differs by so much as a space, and a
  // version bump discards every cached verdict.
  trackInterest: (id: number) =>
    send<InterestCard>(`/api/interests/${id}/track`, "POST"),
  // Turning a suggestion down is a tombstone, not a delete: The nightly
  // clustering reads it and stops offering the same subject. DELETE undoes it.
  dismissInterest: (id: number) =>
    send<{ dismissed: boolean }>(`/api/interests/${id}/dismiss`, "POST"),
  undismissInterest: (id: number) =>
    send<{ dismissed: boolean }>(`/api/interests/${id}/dismiss`, "DELETE"),
  // My own verdict on a card: The ground truth `ut interests-score` measures
  // the judge against. Takes every match in the card (one card is one judgment).
  // null clears. `reason` is my words on why a card is wrong, which is the part
  // a prompt or term change can actually be written against.
  rateHit: (id: number, msgIds: number[], relevant: boolean | null,
            reason?: string) =>
    sendJson<unknown>(`/api/interests/${id}/feedback`,
                      { msg_ids: msgIds, relevant, reason: reason ?? null }),
  // Debug only (the detail page's debug panel).
  interestTerms: (id: number) =>
    get<InterestTerm[]>(`/api/interests/${id}/terms`),
  // The saved/bookmarked messages, newest-saved first.
  saved: () => get<SavedPage>("/api/saved"),
  // Everything currently snoozed (chats + threads), soonest-to-wake first.
  snoozed: () => get<SnoozedPage>("/api/snoozed"),
  muted: () => get<ThreadPage>("/api/muted"),
  // What has arrived since `since` that is worth interrupting for. See
  // server.notifications for the rule. The client only decides whether to show.
  notifications: (since: number) => get<NotifyPage>(`/api/notifications?since=${since}`),
  // Which notifications are still worth showing. Relayed straight to the service
  // worker, which does the closing. See lib/useNotify.ts, web/public/sw.js.
  notifyClear: () => get<NotifyClear>("/api/notifications/clear"),
  // Web Push: the same notifications for a browser that ISN'T running, which on
  // a phone is the only kind there is. `key` is the VAPID public key to
  // subscribe with, null where the server has none. See lib/useNotify.ts.
  pushKey: () => get<{ key: string | null }>("/api/push/key"),
  pushSubscribe: (sub: { endpoint: string; keys: Record<string, string>; ua: string }) =>
    sendJson<unknown>("/api/push/subscribe", sub),
  pushUnsubscribe: (endpoint: string) =>
    sendJson<unknown>("/api/push/unsubscribe", { endpoint }),
  // jid_key -> display name, for resolving WhatsApp ids the UI would otherwise
  // show (mentions in text, bare-id senders). Loaded once. See lib/contacts.tsx.
  contacts: () => get<Record<string, string>>("/api/contacts"),
  // Who can be @-mentioned in one chat: Everyone who has spoken in it, most
  // recent first. Feeds the composer's picker (lib/mentions).
  chatPeople: (chatId: string) =>
    get<ChatPerson[]>(`/api/chats/${encodeURIComponent(chatId)}/people`),
  // The emoji I react with most, most first. Server-ranked from the last year
  // of reactions, decayed so recent ones win. May be shorter than asked for on
  // a young archive. See components/Composer.tsx.
  topEmoji: () => get<string[]>("/api/emoji"),
  // Bridge device-linking status (drives the /pair page's QR poll).
  pairStatus: () => get<PairStatus>("/api/pair/status"),
  // URL for a message's attached media (image/video/file), served by msg_id.
  mediaUrl: (msgId: number) => `/api/media/${msgId}`,
  // Words and meaning at once. The app asks twice: `rerank` false answers fast,
  // true a few seconds later with a model's order, and replaces the first.
  search: (q: string, rerank: boolean) =>
    get<SearchPage>(`/api/search?q=${encodeURIComponent(q)}${rerank ? "&rerank=true" : ""}`),
  // The third kind of match the list pane shows: Groups you have in common with
  // whoever the query names.
  searchPeople: (q: string) =>
    get<PersonHitPage>(`/api/search/people?q=${encodeURIComponent(q)}`),

  // Read/archive mutations (the app's only writes).
  archiveThread: (id: number) =>
    send<{ archived: boolean }>(`/api/threads/${id}/archive`, "POST"),
  unarchiveThread: (id: number) =>
    send<{ archived: boolean }>(`/api/threads/${id}/archive`, "DELETE"),
  // Archive returns `undo_ts`, the stamp shared by every message it marked, so an
  // undo reopens exactly what this archive covered and nothing an earlier one did.
  archiveChat: (chatId: string) =>
    send<{ archived_count: number; undo_ts: number }>(
      `/api/chats/${encodeURIComponent(chatId)}/archive`, "POST"),
  // Pin or unpin a chat: At once here, and on WhatsApp once the bridge has
  // carried it there.
  pinChat: (chatId: string, pinned: boolean) =>
    send<{ pinned: boolean }>(
      `/api/chats/${encodeURIComponent(chatId)}/pin`, pinned ? "POST" : "DELETE"),
  // Un-archive a chat. Pass `since` (the archive's undo_ts) to reopen only what
  // that archive covered; omit it to reopen the chat's whole history.
  unarchiveChat: (chatId: string, since?: number) =>
    send<{ restored_count: number }>(
      `/api/chats/${encodeURIComponent(chatId)}/archive`
      + (since != null ? `?since=${since}` : ""), "DELETE"),
  // Archive an explicit set of messages: The narrowest triage scope there is,
  // and the one an Interests hit card needs: A card is a run of matched messages,
  // usually in a chat that has no threads to archive.
  archiveMessages: (msgIds: number[]) =>
    sendJson<{ archived_count: number; undo_ts: number }>(
      "/api/messages/archive", { msg_ids: msgIds }),
  unarchiveMessages: (msgIds: number[]) =>
    sendJson<{ restored_count: number }>(
      "/api/messages/archive", { msg_ids: msgIds }, "DELETE"),
  // Save / un-save (bookmark) a message. Idempotent set: The client owns the
  // desired state, so repeated taps are safe.
  saveMessage: (msgId: number, saved: boolean) =>
    sendJson<{ msg_id: number; saved: boolean }>(
      `/api/messages/${msgId}/save`, { saved }),

  // Snooze / unsnooze a thread or a chat. `until` is an epoch (see nextSixAm);
  // unsnooze takes no body. Snoozing a threaded chat snoozes its unread threads.
  snoozeThread: (id: number, until: number) =>
    sendJson<{ snoozed: boolean; snooze_until: number }>(
      `/api/threads/${id}/snooze`, { until }),
  unsnoozeThread: (id: number) =>
    send<{ snoozed: boolean }>(`/api/threads/${id}/snooze`, "DELETE"),
  snoozeChat: (chatId: string, until: number) =>
    sendJson<{ snoozed: boolean; snooze_until: number }>(
      `/api/chats/${encodeURIComponent(chatId)}/snooze`, { until }),
  unsnoozeChat: (chatId: string) =>
    send<{ snoozed: boolean }>(
      `/api/chats/${encodeURIComponent(chatId)}/snooze`, "DELETE"),
  // Mute is threads-only and has no time box: It hides the thread for good,
  // including messages that haven't arrived yet. Unmute from the Muted view.
  muteThread: (id: number) =>
    send<{ muted: boolean }>(`/api/threads/${id}/mute`, "POST"),
  unmuteThread: (id: number) =>
    send<{ muted: boolean }>(`/api/threads/${id}/mute`, "DELETE"),
  // "This thread is cut wrong", plus why. Changes nothing the app shows: It
  // files a complaint about the disentanglement for later analysis.
  flagThread: (id: number, reason: string) =>
    sendJson<{ flagged: boolean }>(`/api/threads/${id}/flag`, { reason }),
  // A question about the thread, answered from its messages by an LLM.
  // `history` is what was asked before in the same box, oldest first.
  askThread: (id: number, question: string, history: QaTurn[]) =>
    sendJson<{ answer: string }>(`/api/threads/${id}/ask`, { history, question }),
  // `onText` gets each piece of the answer as it is written.
  askAll: (question: string, history: QaTurn[], onText: (text: string) => void) =>
    askStream({ history, question }, onText),
  // An idea or gripe about the APP (the hamburger menu's Feedback item), with
  // the screen it was written on. Write-only: read the pile with `ut feedback`.
  appFeedback: (note: string, url: string, view: string) =>
    sendJson<{ id: number }>("/api/feedback", { note, url, view }),
  // Queue an outbound message/reaction for the bridge to send (q/r/a). The
  // bridge only actually sends when UNTHREAD_BRIDGE_ALLOW_SEND is on. Until then this
  // just enqueues. See docs/wa-send.md.
  send: (chatId: string, body: SendBody) =>
    sendJson<SendQueued>(
      `/api/chats/${encodeURIComponent(chatId)}/send`, body),
  // The same queue, for a pasted image. Multipart rather than JSON so the bytes
  // aren't base64 in a request body; the composer's text rides along as the
  // caption. See server.enqueue_send_media.
  sendMedia: (chatId: string, body: SendMediaBody) => {
    const fd = new FormData();
    fd.append("action_id", body.action_id);
    fd.append("caption", body.caption);
    if (body.target_msg_id != null) {
      fd.append("target_msg_id", String(body.target_msg_id));
    }
    fd.append("file", body.file);
    return sendForm<SendQueued>(
      `/api/chats/${encodeURIComponent(chatId)}/send-media`, fd);
  },
  // The chat's messages waiting for their time (SendBody.send_at), soonest first.
  scheduled: (chatId: string) =>
    get<ScheduledPage>(`/api/chats/${encodeURIComponent(chatId)}/scheduled`),
  // Take one back, or clear a missed one. 409 once it is being sent.
  cancelScheduled: (chatId: string, actionId: string) =>
    send<{ cancelled: boolean }>(
      `/api/chats/${encodeURIComponent(chatId)}/scheduled/${encodeURIComponent(actionId)}`,
      "DELETE"),
  sendStatus: (actionId: string) =>
    get<{ status: "pending" | "sent" | "gave_up" | "cancelled" }>(
      `/api/sends/${encodeURIComponent(actionId)}`),
  // Sends that could not go out within 3 minutes. They wait for sendHeld or cancelHeld.
  heldSends: () => get<HeldPage>("/api/sends/held"),
  sendHeld: (actionId: string) =>
    send<{ queued: boolean }>(`/api/sends/held/${encodeURIComponent(actionId)}/send`, "POST"),
  cancelHeld: (actionId: string) =>
    send<{ cancelled: boolean }>(`/api/sends/held/${encodeURIComponent(actionId)}`, "DELETE"),
};

export interface HeldSend {
  action_id: string;
  chat_id: string;
  chat_name: string | null;
  kind: "text" | "reply" | "react" | "edit" | "image";
  body: string;
  due_at: number;
}

export interface HeldPage {
  sends: HeldSend[];
}

export interface ScheduledSend {
  action_id: string;
  body: string;
  send_at: number;
  // "sending": Its time has come and it can no longer be cancelled. "missed":
  // The bridge was down until more than 3 minutes past it, so it never went out.
  state: "scheduled" | "sending" | "missed";
}

export interface ScheduledPage {
  sends: ScheduledSend[];
}

export interface SendMediaBody {
  action_id: string;       // client-minted UUID (idempotency key), as SendBody
  file: File;
  caption: string;         // the composer's text, sent with the picture
  target_msg_id?: number;  // reply: The message being answered, if any
}

export type SendKind = "text" | "reply" | "react" | "edit";
export interface SendBody {
  action_id: string;       // client-minted UUID (idempotency key)
  kind: SendKind;
  text: string;            // message body, or the reaction emoji
  target_msg_id?: number;  // reply/react/edit: The message being acted on
  send_at?: number;        // text/reply: Hold it back until this epoch second
}

// WhatsApp's edit window. Only used to hide a pencil that would fail: The
// server enforces the real one (server.py _EDIT_WINDOW_S) and 409s past it.
const EDIT_WINDOW_S = 15 * 60;

/** Can I still edit this message? Mine, text, addressable by wire id, and inside
 *  WhatsApp's window. `reactable` is the wire-id half, which edit needs too:
 *  without a full stanza_id there is nothing to address the edit to. */
export function canEdit(m: MessageOut): boolean {
  if (!m.from_me || !m.reactable || m.is_media) return false;
  return Date.now() / 1000 - m.ts < EDIT_WINDOW_S;
}
export interface SendQueued {
  action_id: string;
  chat_id: string;
  kind: SendKind;
  body: string;
  status: string;
  send_at: number | null;
}

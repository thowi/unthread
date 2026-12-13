import { useCallback, useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { api, NotifyItem } from "../api/client";
import { useContactNames, resolveMentions } from "./contacts";
import { messageHref } from "./deepLink";
import { usePersistedBool } from "./usePersisted";

// Browser notifications for what arrives while you are somewhere else.
//
// The relevance rule is the server's (server._notify_worthy) and it is one line:
// the chat is not muted in WhatsApp. Everything here is about WHEN to interrupt,
// not what about: The archive takes thousands of messages a week, and muting the
// noisy groups on the phone is what cuts it down.

const ENABLED_KEY = "ui:notify";

/** The opt-in, remembered across reloads. Separate from the browser's own
 *  permission: Permission is granted once and forever, this is the switch you
 *  can flip back off without going through browser settings. */
export function useNotifyEnabled(): [boolean, (v: boolean) => void] {
  return usePersistedBool(ENABLED_KEY, false);
}

/** Ask the browser, and only then turn ours on. Returns whether it stuck,
 *  a denied prompt can't be re-asked from script, so the caller has to say so
 *  rather than leave a switch that looks on and does nothing. */
export async function requestNotifyPermission(): Promise<boolean> {
  if (!("Notification" in window)) return false;
  if (Notification.permission === "denied") return false;
  const ok = Notification.permission === "granted"
    || (await Notification.requestPermission()) === "granted";
  if (ok) {
    void notifyWorker();         // in place before the first one arrives
    void subscribePush();
  }
  return ok;
}

// The worker that routes clicks (web/public/sw.js), registered on first need.
// Notifications shown THROUGH it are the service worker's, so its
// `notificationclick` gets them and can focus whichever window is already
// showing the app: A page-owned `new Notification` can only ever reach back to
// the single page that created it. Registered when notifications are switched on
// rather than at startup: It does this one job, so a session that never asks for
// notifications never installs a worker.
let registering: Promise<ServiceWorkerRegistration | null> | undefined;

function notifyWorker(): Promise<ServiceWorkerRegistration | null> {
  if (!("serviceWorker" in navigator)) return Promise.resolve(null);
  registering ??= navigator.serviceWorker
    .register("/sw.js")
    .then(() => navigator.serviceWorker.ready)
    .catch(() => null);
  return registering;
}

// ---------------------------------------------------------------- web push --
// Everything above draws notifications from a page that is RUNNING. A phone
// doesn't run one: iOS suspends a home-screen web app the moment it leaves the
// foreground, so the poll below never fires there and never will. Web Push is
// the other road: The server sends, the push service holds it, and the worker
// wakes up to draw it (web/public/sw.js, server.push_new).
//
// Both roads stay on: On a desktop that keeps the tab alive the in-page one is
// still the quicker of the two, and the two tag their notifications identically
// so the same message can only ever occupy one slot on screen.

/** The VAPID key as the raw bytes `pushManager.subscribe` wants. It is handed to
 *  us base64url, which is not one of the forms that call accepts. */
function keyBytes(b64: string) {
  const raw = atob((b64 + "=".repeat((4 - (b64.length % 4)) % 4))
    .replace(/-/g, "+").replace(/_/g, "/"));
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

/** Subscribe this browser, and tell the server where to reach it.
 *
 *  Run on every load with notifications on, not only when they are switched on:
 *  a browser may rotate or drop its subscription at any time, and this is what
 *  puts the new one on file. Re-sending an unchanged one is a no-op server-side.
 *
 *  Best-effort. A server with no VAPID key, a browser with no push support, a
 *  refused subscribe: All of them just leave the in-page path doing the work. */
async function subscribePush(): Promise<void> {
  try {
    const reg = await notifyWorker();
    if (!reg || !("pushManager" in reg)) return;
    const { key } = await api.pushKey();
    if (!key) return;
    const sub = await reg.pushManager.subscribe({
      // Required, and on iOS enforced: Every push must show something. The
      // worker's one exception is a window that already has focus.
      userVisibleOnly: true,
      applicationServerKey: keyBytes(key),
    });
    const { endpoint, keys } = sub.toJSON();
    if (!endpoint || !keys) return;
    await api.pushSubscribe({ endpoint, keys, ua: navigator.userAgent });
  } catch {
    // Nothing to say and nothing to fix from here: Notifications keep working
    // wherever a page is running, which is every case but the phone.
  }
}

/** Drop this browser's subscription when notifications are switched off, at both
 *  ends. Skipping the server would leave it pushing at an endpoint whose browser
 *  has stopped listening, until the push service finally calls it dead. */
export async function unsubscribePush(): Promise<void> {
  try {
    const reg = await notifyWorker();
    const sub = await reg?.pushManager.getSubscription();
    if (!sub) return;
    await api.pushUnsubscribe(sub.endpoint);
    await sub.unsubscribe();
  } catch {
    // Same as above: It is a courtesy, not a step anything depends on.
  }
}

/** Follow a notification click the worker routed here: It focused this window
 *  and posted where to go, so the app walks there instead of reloading. */
export function useNotificationRoute(): void {
  const navigate = useNavigate();
  useEffect(() => {
    if (!("serviceWorker" in navigator)) return;
    const onMessage = (e: MessageEvent) => {
      const d = e.data;
      if (d?.type === "notification-click" && typeof d.url === "string") {
        navigate(d.url);
      }
    };
    navigator.serviceWorker.addEventListener("message", onMessage);
    return () => navigator.serviceWorker.removeEventListener("message", onMessage);
  }, [navigate]);
}

// The app icon on every notification, so a stack of them reads as ours and not
// as the browser's. The manifest's 192px one: that is the size a notification
// asks for, and it is already shipped and cached.
const ICON = "/icon-192.png";

// Show at most this many FROM ONE CHAT as themselves. Past it the chat collapses
// to a line of its own. Four notifications stacked is already a wall, and the
// point of the summary is that you go and look rather than read them in the
// corner of the screen.
const MAX_INDIVIDUAL = 3;

// And at most this many chats before even those collapse into one global line.
const MAX_CHATS = 3;

// How many message ids to remember as already-shown. The cursor alone isn't
// enough: A phone backup can re-ingest a message we just notified about with the
// same timestamp, and a duplicate notification is worse than a missed one.
const SEEN_CAP = 300;

/** One notification to draw: What to show, where it goes, and the `data` that
 *  lets the worker decide later whether it still belongs on screen. */
interface Plan {
  title: string;
  text: string;
  tag: string;
  to: string;
  data: { kind: "one" | "chat" | "many"; chat_id?: string; msg_id?: number; ts: number };
}

/** Group `items` into the notifications to draw: Individually while a chat has
 *  few, one line per chat past that, one line for everything past MAX_CHATS.
 *
 *  Per chat rather than globally, because a summary spanning chats can only
 *  point at /chats and carries no chat_id, so nothing can later tell whether it
 *  has been dealt with. server._push_items builds the same list for the push
 *  road, and the two must agree on the tags: Where both reach the same browser,
 *  a shared tag is what keeps one message in one slot. */
function plan(items: NotifyItem[], resolve: (body: string | null) => string): Plan[] {
  const groups = new Map<string, NotifyItem[]>();
  for (const it of items) {
    const g = groups.get(it.chat_id);
    if (g) g.push(it); else groups.set(it.chat_id, [it]);
  }
  const newestOf = (g: NotifyItem[]) => g.reduce((a, b) => (b.ts > a.ts ? b : a));
  if (groups.size > MAX_CHATS) {
    const names = [...groups.values()].map((g) => g[0].chat_name ?? g[0].chat_id);
    return [{
      title: `${items.length} new messages`, text: names.slice(0, 3).join(", "),
      tag: "ut-many", to: "/chats",
      data: { kind: "many", ts: newestOf(items).ts },
    }];
  }
  const out: Plan[] = [];
  for (const [chatId, group] of groups) {
    if (group.length > MAX_INDIVIDUAL) {
      const newest = newestOf(group);
      out.push({
        title: newest.chat_name ?? chatId, text: `${group.length} new messages`,
        tag: `ut-chat-${chatId}`, to: messageHref(newest),
        data: { kind: "chat", chat_id: chatId, msg_id: newest.msg_id, ts: newest.ts },
      });
      continue;
    }
    for (const it of group) {
      const { title, text } = lines(it, resolve(it.body));
      // The href is the destination every other list points at (lib/deepLink):
      // The message where it lives, not the chat, and not the top of its thread.
      out.push({
        title, text, tag: `ut-${it.msg_id}`, to: messageHref(it),
        data: { kind: "one", chat_id: chatId, msg_id: it.msg_id, ts: it.ts },
      });
    }
  }
  return out;
}

// What an attachment is called in a notification, keyed by media_kind. Emoji
// because the body is one short line with no room for a label, and WhatsApp's
// own notifications read the same way. The server builds the identical string
// for the push road: Keep this in step with server._MEDIA_NOUN.
const MEDIA_NOUN: Record<string, string> = {
  audio: "🎤 Voice message", contact: "👤 Contact card",
  document: "📎 Document", image: "📷 Photo",
  sticker: "🖼️ Sticker", video: "🎥 Video",
};

/** The body for a media message: Its caption behind the kind's emoji, or the
 *  kind's own name when there is no caption. Media with neither notified as an
 *  empty line, which is the whole of app feedback #2.
 *
 *  The length rides along for audio and video when the bridge captured one. Rows
 *  from a phone backup carry none, and simply show without it. */
function mediaBody(it: NotifyItem, body: string): string {
  const noun = MEDIA_NOUN[it.media_kind ?? ""];
  if (!noun) return body;
  if (body) return `${noun.split(" ")[0]} ${body}`;
  const secs = it.media_duration;
  if (!secs) return noun;
  return `${noun} (${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")})`;
}

/** Title and body for one item. The person leads, the chat follows, the message
 *  or reaction comes last (app feedback #7). `sender` carries the person and is
 *  set only in a group, for a reaction as much as for a message: in a 1:1 the
 *  chat title already IS them. The `@` separator is WhatsApp's own. The push road
 *  builds the identical strings: keep this in step with server._push_lines. */
function lines(it: NotifyItem, rawBody: string): { title: string; text: string } {
  const chat = it.chat_name ?? it.chat_id;
  const title = it.sender ? `${it.sender} @ ${chat}` : chat;
  const body = mediaBody(it, rawBody);
  if (it.kind === "reaction") {
    return { title, text: `${it.emoji ?? "👍"} on “${body || "your message"}”` };
  }
  return { title, text: body };
}

/** Returns the cleanup to run when the server says a triage gesture landed (a
 *  `triage` event, see useLiveEvents): Drop the notifications for what was just
 *  archived or snoozed, here and on every other device this browser drew one on.
 *
 *  It only relays. The set comes from the server, which answers "is this dealt
 *  with?" with the same predicates the feed uses, and the closing happens in the
 *  worker, which is what owns the notifications. A browser with no worker keeps
 *  its notifications: A page can only ever see the ones it created itself. */
export function useNotifyClear(): () => void {
  return useCallback(async () => {
    try {
      const reg = await notifyWorker();
      if (!reg?.active) return;
      reg.active.postMessage({ type: "ut-clear", clear: await api.notifyClear() });
    } catch {
      // Same as the poll: The next gesture retries, and a notification that
      // outlives its message is stale, not wrong.
    }
  }, []);
}

/** Returns a poll to run whenever the server says something changed (see
 *  useLiveEvents). Safe to call while the app has focus: It still advances the
 *  cursor, so coming back later doesn't dump everything that arrived meanwhile,
 *  it just doesn't interrupt you with what you are already looking at. */
export function useNotify(): () => void {
  const [enabled] = useNotifyEnabled();
  const names = useContactNames();
  // Everything the poll reads goes through a ref: It must keep ONE identity for
  // the whole session, or useLiveEvents tears down its EventSource to pick up a
  // new callback every time the contacts map or the switch changes.
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const namesRef = useRef(names);
  namesRef.current = names;
  // Start at "now": the backlog from before this tab opened is not news.
  const since = useRef(Math.floor(Date.now() / 1000));
  const seen = useRef(new Set<number>());
  const busy = useRef(false);

  // Already switched on from an earlier session: Get the worker up now rather
  // than on the first arrival, which is the one moment there is nothing to spare.
  // Re-subscribing to push here too, because a browser can rotate or drop its
  // subscription between sessions and only a load would notice.
  useEffect(() => { if (enabled) void subscribePush(); }, [enabled]);

  return useCallback(async () => {
    if (!enabledRef.current || !("Notification" in window)) return;
    if (Notification.permission !== "granted") return;
    if (busy.current) return;          // a burst of bumps is still one poll
    busy.current = true;
    try {
      const page = await api.notifications(since.current);
      // The server's clock, not ours: a skewed browser would otherwise skip a
      // window or replay one forever.
      since.current = page.now;
      const fresh = page.items.filter((it) => !seen.current.has(it.msg_id));
      for (const it of fresh) seen.current.add(it.msg_id);
      if (seen.current.size > SEEN_CAP) {
        seen.current = new Set([...seen.current].slice(-SEEN_CAP));
      }
      // You are looking at the app: The feed itself is the notification.
      if (!fresh.length || document.hasFocus()) return;

      // Through the worker where there is one, so the click can reach whichever
      // window is showing the app. Without one it falls back to a page-owned
      // notification, which can only ever come back to this page: The old
      // behaviour, kept for a browser that has no worker to give us.
      const reg = await notifyWorker();
      // Tagged per message or per chat, so a re-poll replaces rather than stacks.
      const show = (p: Plan) => {
        const opts = { body: p.text, icon: ICON, tag: p.tag };
        if (reg) {
          return reg.showNotification(p.title, { ...opts, data: { ...p.data, url: p.to } });
        }
        const n = new Notification(p.title, opts);
        n.onclick = () => {
          window.focus();
          // A full navigation, not the SPA router: This hook has no router
          // context of its own, and the tab may have sat idle for hours.
          window.location.assign(p.to);
        };
      };
      for (const p of plan(fresh, (b) => resolveMentions(b, namesRef.current))) show(p);
    } catch {
      // A failed poll is not worth surfacing: The next bump retries, and the
      // cursor hasn't moved, so nothing is lost.
    } finally {
      busy.current = false;
    }
  }, []);
}

// Notification routing, and drawing the ones the server pushes.
//
// A notification created by a page (`new Notification`) belongs to that one
// page: its click handler runs there, and `window.focus()` can only bring back
// the very tab that made it. If you had since reloaded, closed that tab, or
// opened the app in a second one, there was nobody left to answer the click and
// the browser opened yet another tab on top of the app you already had up.
//
// A service worker outlives every page, so `clients.matchAll` can find whichever
// window IS showing the app and focus that one. Opening a new window is the last
// resort here rather than the only move. This is why every app that gets this
// right ships a worker.
//
// It deliberately has NO fetch handler: It never sees a request, so it cannot
// serve a stale build. Caching the app shell is a separate decision nobody has
// asked for, and getting it wrong is how a deploy stops arriving.

// Take over immediately instead of waiting for every tab to close: A worker that
// only draws and routes notifications has no old state to keep consistent with,
// and waiting means the first session after a deploy still has the old behaviour.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  await self.clients.claim();
  // One row the moment this worker takes over, before any push arrives. It is
  // the only thing that separates "the device never got this worker" from "the
  // worker ran and said nothing", and those two have opposite fixes. The server
  // sent 86 pushes and got back zero rows, with no request in the access log at
  // all, so one of the two is true and the log could not say which.
  await report("boot", {});
})()));

// Bump by hand on any change below. Every report carries it, so a row names the
// worker that wrote it: An old worker still installed on a device reports an old
// number instead of looking like a new worker behaving badly.
const SW_VER = 3;

// ------------------------------------------------------------ diagnostics --
// Report what this device did with a push (server.push_debug writes it to
// push_log, read with `ut push-log`).
//
// Every rule in this file runs on the device and left no trace anywhere. Three
// reports of a days-old reaction announcing itself again (app feedback #6, #8,
// #10) therefore had nothing behind them: The server could prove only what it
// sent, and by its own watermarks it was sending nothing. What was missing is
// what the device was HOLDING, and which branch below drew.
//
// Best-effort. Awaited inside the handler's waitUntil, because the browser is
// free to kill the worker the moment that promise settles.
let subscribed;

function endpoint() {
  if (!subscribed) {
    subscribed = self.registration.pushManager.getSubscription()
      .then((s) => (s && s.endpoint) || null)
      .catch(() => null);
  }
  return subscribed;
}

async function report(kind, detail) {
  try {
    await fetch("/api/push/debug", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ kind, endpoint: await endpoint(),
                             detail: { ...detail, ver: SW_VER } }),
    });
  } catch {
    // Offline, signed out, or a server that predates the endpoint. A missing log
    // line is not worth failing a notification over.
  }
}

// What a notification on screen IS, for the log. The `ts` is the point: A zombie
// is a notification whose own timestamp is days old.
function describe(n) {
  const d = n.data || {};
  return { tag: n.tag, ts: typeof d.ts === "number" ? d.ts : null,
           kind: d.kind || null };
}

// Web Push: The server sends, this runs, and the notification appears, with no
// page of ours open anywhere. On iOS that is the ONLY way one ever appears, since
// a home-screen web app is suspended the moment it leaves the foreground and the
// in-page path (web/src/lib/useNotify.ts) needs a page that is executing.
//
// The payload arrives pre-written (server.push_new): Title, body, tag, url and
// data per item. Nothing is decided here, so the two roads to the same message
// can't drift apart, and the shared `tag` means the second one to arrive replaces
// the first rather than showing it twice.
//
// It also carries `clear`, the set of notifications still worth showing, so an
// arrival doubles as a chance to drop what was dealt with on another device. A
// triage gesture sends `clear` with no items at all (server.push_triage).
function showItem(it) {
  return self.registration.showNotification(it.title, {
    body: it.body,
    icon: "/icon-192.png",
    tag: it.tag,
    data: { ...(it.data || {}), url: it.url },
  });
}

// Close what has been dealt with somewhere else, and return what survives.
//
// `clear` is the server's own answer (server._clear_set), not a second one: A
// notification cleared on a rule the feed disagrees with vanishes for something
// still sitting in the list. Three shapes, matching what the server draws: A
// per-message notification lives while its msg_id is listed, a per-chat summary
// while its chat has anything left, and the global one while anything does.
//
// Notifications older than `clear.since` are left alone. Outside that window the
// server cannot tell "dealt with" from "before my time", so it does not guess.
async function clearStale(clear) {
  const msgIds = new Set(clear.msg_ids || []);
  const chatIds = new Set(clear.chat_ids || []);
  const ns = await self.registration.getNotifications();
  const closed = [];
  const survivors = [];
  for (const n of ns) {
    const d = n.data || {};
    let stale;
    if (typeof d.ts !== "number" || d.ts < clear.since) stale = false;
    else if (d.kind === "chat") stale = !chatIds.has(d.chat_id);
    else if (d.kind === "many") stale = msgIds.size === 0;
    else stale = d.kind === "one" && !msgIds.has(d.msg_id);
    if (stale) {
      n.close();
      closed.push(n.tag);
    } else {
      survivors.push(n);
    }
  }
  return { closed, survivors };
}

// Which surviving notification may be re-shown to satisfy userVisibleOnly, or
// undefined for none. The newest, and only from inside `since`.
//
// Both guards come from one 40-hour-old notification putting itself back on
// screen (feedback #3, 2026-08-28). `getNotifications()` promises no order, so
// taking the last of them can hand back the oldest. And a notification older
// than `since` survives only because the server cannot tell "dealt with" from
// "before my time", which is no reason at all to redraw it.
//
// The re-show is silent on a phone, where the notification is still on the lock
// screen and the same tag replaces it in place. On a desktop the banner is gone
// seconds after it appeared and only the notification centre still holds it, so
// the same call draws a FRESH banner. That is the zombie: A message from two
// days ago, announced again because something unrelated was archived.
function redrawable(survivors, since) {
  let best;
  for (const n of survivors) {
    const ts = (n.data || {}).ts;
    if (typeof ts !== "number" || ts < since) continue;
    if (!best || ts > best.data.ts) best = n;
  }
  return best;
}

// Chromium's push services: Chrome, Brave and Opera on FCM, Edge on WNS. They
// need no redraw at all. Chromium accepts a push that draws nothing while ANY
// notification of ours is still up, or while an app tab is visible, and beyond
// that spends a silent-push budget (push_messaging_notification_manager.cc).
//
// There the redraw only ever cost an alert. A desktop that clicked or dismissed
// everything holds nothing, so every archive drew `fallback`, the newest open
// message, as a fresh banner hours after it first rang (feedback #13, #14: both
// caught in push_log, 30 seconds before the note).
const QUIET_OK = /^https:\/\/(fcm\.googleapis\.com|[^/]+\.notify\.windows\.com)\//;

// A live page relays the same cleanup set here (web/src/lib/useNotify.ts). It
// can't do the closing itself: These notifications belong to the worker, and a
// page only ever sees the ones it created.
self.addEventListener("message", (e) => {
  if (e.data && e.data.type === "ut-clear" && e.data.clear) {
    e.waitUntil((async () => {
      const held = (await self.registration.getNotifications()).map(describe);
      const { closed, survivors } = await clearStale(e.data.clear);
      await report("relay", {
        held, closed, kept: survivors.map((n) => n.tag),
        clear_since: e.data.clear.since,
      });
    })());
  }
});

self.addEventListener("push", (e) => {
  const p = (e.data && e.data.json()) || {};
  // Built out here, and reported in the `finally` below. Everything between is
  // browser API that can reject, and a throw used to take the report down with
  // it: The device then looked exactly like one that never ran this worker.
  const log = { why: "", drew: [] };
  e.waitUntil((async () => {
    try {
      // Read before anything closes: What this device was already holding is half
      // the evidence, and clearStale is about to change it.
      const held = (await self.registration.getNotifications()).map(describe);
      // Before the focus check: A focused window draws nothing, but it is still a
      // device holding notifications for things already dealt with.
      const cleared = p.clear ? await clearStale(p.clear)
                              : { closed: [], survivors: [] };
      const survivors = cleared.survivors;
      const windows = await self.clients.matchAll({
        type: "window",
        includeUncontrolled: true,
      });
      const items = p.items || [];
      // One row per push, whichever branch runs: `why` names the branch, `drew`
      // names the tags it put on screen. A `drew` the server never sent, or one
      // whose `held` entry is days old, is the bug reproducing itself in the log.
      Object.assign(log, {
        held, closed: cleared.closed, kept: survivors.map((n) => n.tag),
        sent: items.map((it) => it.tag),
        clear_since: p.clear ? p.clear.since : null,
        fallback: p.fallback ? p.fallback.tag : null,
      });
      // You are looking at the app: The feed itself is the notification. This is
      // the server's blind spot: It can't see focus, so the check has to be here.
      if (windows.some((c) => c.focused)) {
        log.why = "focused";
      } else {
        const redraw = p.clear && redrawable(survivors, p.clear.since);
        if (items.length) {
          log.why = "items";
          log.drew = log.sent;
          await Promise.all(items.map(showItem));
        } else if (QUIET_OK.test((await endpoint()) || "")) {
          log.why = "quiet";
        } else if (redraw) {
          // A push that draws nothing is not allowed: iOS enforces userVisibleOnly
          // and puts up its own "updated in the background" line instead, and
          // repeating that can cost the subscription. Re-showing a survivor on its
          // UNCHANGED tag replaces it in place, and a replace does not alert
          // (`renotify` defaults to false). A DIFFERENT tag here would turn every
          // cleanup into a buzz.
          log.why = "redraw";
          log.drew = [redraw.tag];
          await self.registration.showNotification(redraw.title, {
            body: redraw.body, icon: "/icon-192.png",
            tag: redraw.tag, data: redraw.data });
        } else if (p.fallback) {
          // Nothing on screen to re-show, so draw the one thing that IS still open.
          // Rare, and the alert it costs is for a real unread message.
          log.why = "fallback";
          log.drew = [p.fallback.tag];
          await showItem(p.fallback);
        } else {
          log.why = "nothing";
        }
      }
    } catch (err) {
      log.error = String(err);
    } finally {
      await report("push", log);
    }
  })());
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const to = (e.notification.data && e.notification.data.url) || "/";
  const clicked = describe(e.notification);
  e.waitUntil((async () => {
    const windows = await self.clients.matchAll({
      type: "window",
      // Pages loaded before this worker activated are not controlled by it, and
      // they are exactly the ones already open when notifications were switched
      // on. Leaving them out would reintroduce the bug on the first session.
      includeUncontrolled: true,
    });
    const open = windows.find((c) => new URL(c.url).origin === self.location.origin);
    if (open) {
      await open.focus();
      // Hand the route to the page rather than navigating it: The app is a SPA,
      // so its own router gets there without throwing the loaded app away.
      // `navigate` would also reject outright on an uncontrolled client.
      // main.tsx listens.
      open.postMessage({ type: "notification-click", url: to });
    } else {
      await self.clients.openWindow(to);
    }
    // AFTER the focus, never before it. A notificationclick may focus or open a
    // window because the click granted this worker that permission, and an
    // awaited fetch in front of it is exactly the kind of gap that spends it.
    // Which notification was clicked, and how old it was: A click on something
    // days old says the reader saw it NOW, whatever was drawn when.
    await report("click", { ...clicked, url: to });
  })());
});

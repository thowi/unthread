import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";

// Query-key prefixes whose data reflects message/reaction content. On a server
// "changed" bump we invalidate all of them; only ACTIVE (mounted) queries actually
// refetch, so listing broadly is cheap. Search is intentionally omitted (its
// results aren't expected to update live and re-running FTS on every bump is waste).
//
// Interests belong here because the server writes them AFTER the response that
// asked for them: a new interest's first pass and the naming of an un-named one
// both land in the background, and the list would otherwise sit on the empty,
// un-named payload until a manual reload.
const LIVE_PREFIXES: readonly (readonly unknown[])[] = [
  ["chats"], ["chat-messages"], ["thread"],
  ["snoozed"], ["saved"], ["counts"], ["interests"], ["interest"],
];

// No traffic (changed / ping / ready) for this long ⇒ the stream died silently, so
// we tear it down and reconnect. Must exceed the server's ~20s keepalive with room
// for jitter, but stay short enough that recovery feels immediate.
const STALE_MS = 45_000;

// Subscribe to the server's SSE stream (server.py /api/events) and refetch live
// content when it signals a change: This push replaces polling. Self-healing with
// no data poll: EventSource auto-reconnects on a surfaced error, the server re-emits
// `ready` on every (re)connect so we reconcile with one refetch, and a liveness
// watchdog recreates the stream if even the keepalive `ping` stops arriving (a proxy
// half-close that EventSource never surfaces as an error). Cookie auth rides
// same-origin automatically. Mount once, at the app root.
// `onBump` and `onTriage` ride the same stream rather than opening a second one:
// the browser caps EventSource connections per origin, and two streams would also
// disagree about when a change landed. Both must keep a STABLE identity: The
// effect below tears the stream down and reconnects whenever one changes (see
// lib/useNotify).
export function useLiveEvents(onBump?: () => void, onTriage?: () => void) {
  const qc = useQueryClient();
  useEffect(() => {
    let es: EventSource | null = null;
    let invalidateTimer: number | undefined;
    let watchdog: number | undefined;
    let closed = false;

    // Coalesce a burst of bumps (and the connect reconcile) into one refetch pass.
    const invalidate = () => {
      clearTimeout(invalidateTimer);
      invalidateTimer = window.setTimeout(() => {
        for (const key of LIVE_PREFIXES) qc.invalidateQueries({ queryKey: key });
      }, 150);
    };

    // Any traffic proves the stream is alive. Each event resets the deadline.
    const petWatchdog = () => {
      clearTimeout(watchdog);
      watchdog = window.setTimeout(connect, STALE_MS);
    };

    function connect() {
      es?.close(); // also cancels any in-flight native auto-reconnect on the old es
      if (closed) return;
      es = new EventSource("/api/events");
      es.addEventListener("ready", () => { petWatchdog(); invalidate(); }); // (re)connect → reconcile
      es.addEventListener("ping", petWatchdog);                              // idle keepalive
      // Every event refetches. Only the two that mean something for notifications
      // are routed further: "changed" is new content landing, which is exactly
      // when a notification is owed, and "triage" is something being archived or
      // snoozed, which is when one is owed a cleanup. `ready` deliberately fires
      // neither: That is a reconnect, and everything it reconciles was already
      // notified (or predates this tab).
      es.onmessage = (e) => {
        petWatchdog();
        invalidate();
        const type = JSON.parse(e.data)?.type;
        if (type === "changed") onBump?.();
        else if (type === "triage") onTriage?.();
      };
      es.onerror = petWatchdog; // let EventSource retry. The watchdog covers a silent death
      petWatchdog();
    }

    connect();
    return () => {
      closed = true;
      clearTimeout(invalidateTimer);
      clearTimeout(watchdog);
      es?.close();
    };
  }, [qc, onBump, onTriage]);
}

// Shared, consistent date formatting for the whole app.
//
// One rule everywhere: recent timestamps read as relative ("5 min ago",
// "yesterday", "3 days ago"); anything older than a week reads as a short
// absolute date ("27 Jun", or "27 Jun 2025" across a year boundary): More
// useful than "7 months ago" for pinning down when something happened. Pair
// any of these with `absDateTime(ts)` in a `title`/tooltip for the exact time.

const MIN = 60;
const HOUR = 3600;

function absDate(d: Date, withYear: boolean): string {
  return d.toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    ...(withYear ? { year: "numeric" } : {}),
  });
}

export const dayStart = (d: Date) =>
  new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

/** Full absolute timestamp: For `title` tooltips on a relative label. */
export function absDateTime(ts: number | null): string {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** Human, relative-recent date. Short absolute once older than a week. */
export function relDate(ts: number | null, now: number = Date.now()): string {
  if (!ts) return "";
  const then = ts * 1000;
  const diff = Math.max(0, now - then) / 1000; // seconds in the past
  if (diff < 45) return "just now";
  if (diff < 90) return "1 min ago";
  if (diff < 45 * MIN) return `${Math.round(diff / MIN)} min ago`;
  if (diff < 90 * MIN) return "1 hr ago";
  if (diff < 22 * HOUR) return `${Math.round(diff / HOUR)} hr ago`;

  const d = new Date(then);
  const nd = new Date(now);
  const days = Math.round((dayStart(nd) - dayStart(d)) / (24 * HOUR * 1000));
  if (days <= 0) return `${Math.round(diff / HOUR)} hr ago`;
  if (days === 1) return "yesterday";
  if (days < 7) return `${days} days ago`;
  return absDate(d, d.getFullYear() !== nd.getFullYear());
}

/** Ultra-short age for list items: "4 hrs", "3 days", "27 Jun". No "ago". */
export function shortAge(ts: number | null, now: number = Date.now()): string {
  if (!ts) return "";
  const then = ts * 1000;
  const diff = Math.max(0, now - then) / 1000; // seconds in the past
  if (diff < 45) return "now";
  if (diff < 45 * MIN) return `${Math.max(1, Math.round(diff / MIN))} min`;
  if (diff < 22 * HOUR) {
    const h = Math.max(1, Math.round(diff / HOUR));
    return `${h} hr${h === 1 ? "" : "s"}`;
  }
  const d = new Date(then);
  const nd = new Date(now);
  const days = Math.round((dayStart(nd) - dayStart(d)) / (24 * HOUR * 1000));
  if (days <= 0) {
    const h = Math.round(diff / HOUR);
    return `${h} hr${h === 1 ? "" : "s"}`;
  }
  if (days < 7) return `${days} day${days === 1 ? "" : "s"}`;
  return absDate(d, d.getFullYear() !== nd.getFullYear());
}

/** Just the clock, for a message inside a feed that already says which day. */
export function clockTime(ts: number | null): string {
  if (!ts) return "";
  return new Date(ts * 1000)
    .toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

/** The day a feed message belongs to: "Today", "Yesterday", else the date. */
export function dayLabel(ts: number, now: number = Date.now()): string {
  const d = new Date(ts * 1000);
  const days = Math.round((dayStart(new Date(now)) - dayStart(d)) / (24 * HOUR * 1000));
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days < 7) return d.toLocaleDateString(undefined, { weekday: "long" });
  return absDate(d, d.getFullYear() !== new Date(now).getFullYear());
}

export type DayGroup = "Today" | "Last 7 days" | "Earlier";

/** The section a list row dated `ts` belongs to, in local calendar days. */
export function dayGroup(ts: number | null, now: number = Date.now()): DayGroup {
  if (!ts) return "Earlier";
  const d = new Date(now);
  if (ts * 1000 >= dayStart(d)) return "Today";
  // Counted in dates, not in 24 h steps: A day with a clock change is
  // an hour longer or shorter.
  const weekAgo = new Date(d.getFullYear(), d.getMonth(), d.getDate() - 7);
  return ts * 1000 >= weekAgo.getTime() ? "Last 7 days" : "Earlier";
}

/** A thread's active span as relative labels. Multi-day spans keep both ends. */
export function relRange(
  start: number | null,
  end: number | null,
  now: number = Date.now(),
): string {
  if (!start) return "";
  const e = end ?? start;
  const sameDay =
    new Date(start * 1000).toDateString() === new Date(e * 1000).toDateString();
  return sameDay ? relDate(e, now) : `${relDate(start, now)} to ${relDate(e, now)}`;
}

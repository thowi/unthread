import { useSyncExternalStore } from "react";
import { dayStart } from "./dates";

// One clock the whole app can subscribe to.
//
// Relative labels ("3 min", "yesterday") are computed while rendering, so a list
// left open keeps saying what was true when it last rendered: A chat that
// arrived "now" still reads "now" an hour later. Ticking a shared value re-runs
// every subscriber together.
//
// Shared rather than a timer each: A chat list is ~50 rows, and 50 intervals
// would drift apart and repaint them one by one.
const TICK_MS = 60_000;

let now = Date.now();
const subs = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;

function tick() {
  now = Date.now();
  subs.forEach((fn) => fn());
}

function subscribe(fn: () => void) {
  subs.add(fn);
  if (!timer) {
    timer = setInterval(tick, TICK_MS);
    // A sleeping machine doesn't run intervals, and a throttled background tab
    // barely does, so coming back is exactly when the labels are furthest out.
    document.addEventListener("visibilitychange", tick);
  }
  return () => {
    subs.delete(fn);
    if (subs.size === 0) {
      clearInterval(timer);
      timer = undefined;
      document.removeEventListener("visibilitychange", tick);
    }
  };
}

/** Wall-clock ms, refreshed once a minute. Pass it to `relDate`/`shortAge` so
 *  their labels age on screen instead of freezing at first render. */
export function useNow(): number {
  return useSyncExternalStore(subscribe, () => now, () => now);
}

const today = () => dayStart(new Date());

/** Local midnight in ms. Checked on the same tick, but renders its caller only
 *  when the day changes. */
export function useToday(): number {
  return useSyncExternalStore(subscribe, today, today);
}

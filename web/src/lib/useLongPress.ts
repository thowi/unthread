import { useRef } from "react";

// Press and hold on a touch screen to open a row's action sheet: The phone's
// answer to the buttons a desktop reveals on hover (see components/ActionSheet).
//
// Touch events rather than @use-gesture: The swipe next to it locks to the x
// axis, so it never sees the vertical move that means "this was a scroll, not a
// press". These do, and cancel on either axis.
const HOLD_MS = 450;
const SLOP = 10; // px of finger drift still counted as holding still
// How long the ending touch's compatibility click can take to arrive.
const COMPAT_CLICK_MS = 400;

// Swallow the one click the ending touch is about to synthesize.
//
// By the time the finger lifts, the sheet the press opened has put its overlay
// UNDER it, and the browser hit-tests the compatibility click against whatever
// is topmost then. So the click lands on that overlay, whose onClick closes the
// drawer (@mantine/core ModalBaseOverlay), so the sheet appears and vanishes on
// the one press. preventDefault on touchend does not stop it: Only a canceled
// touchstart or touchmove suppresses compatibility mouse events, and React
// registers touchstart passively, so it cannot be canceled. Hold a second longer
// and the browser drops the click by itself, which is exactly why a slow press
// kept the sheet and a normal one lost it.
//
// Capture phase, so it never reaches the overlay, and one-shot either way: The
// first click or the timeout, whichever comes first. It must not outlive the
// gesture, or it eats the reader's first real tap on the sheet.
function swallowCompatClick(): void {
  let timer = 0;
  const off = () => {
    window.clearTimeout(timer);
    document.removeEventListener("click", stop, true);
  };
  const stop = (e: MouseEvent) => { e.preventDefault(); e.stopPropagation(); off(); };
  timer = window.setTimeout(off, COMPAT_CLICK_MS);
  document.addEventListener("click", stop, true);
}

// Spread onto the row; `style` is merged by the caller, which has its own.
type LongPressProps = {
  onTouchStart?: (e: React.TouchEvent) => void;
  onTouchMove?: (e: React.TouchEvent) => void;
  onTouchEnd?: (e: React.TouchEvent) => void;
  onTouchCancel?: () => void;
  onContextMenu?: (e: React.MouseEvent) => void;
  style?: React.CSSProperties;
};

// Callers pass a handler only where the gesture applies (touch pointers), so
// its absence is the off switch.
export function useLongPress(onLongPress?: () => void): LongPressProps {
  const timer = useRef<number | null>(null);
  const from = useRef<{ x: number; y: number } | null>(null);
  const fired = useRef(false);

  const cancel = () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
  };

  const on = !!onLongPress;
  const onTouchStart = (e: React.TouchEvent) => {
    if (!on) return;
    const t = e.touches[0];
    from.current = { x: t.clientX, y: t.clientY };
    fired.current = false;
    cancel();
    timer.current = window.setTimeout(() => {
      fired.current = true;
      // The little confirmation a phone gives for a gesture that opened
      // something. Not everywhere (iOS Safari has no Vibration API), so it can
      // only ever be a bonus, never the feedback itself: The sheet is that.
      navigator.vibrate?.(12);
      onLongPress!();
    }, HOLD_MS);
  };

  const onTouchMove = (e: React.TouchEvent) => {
    const start = from.current;
    if (timer.current === null || !start) return;
    const t = e.touches[0];
    if (Math.hypot(t.clientX - start.x, t.clientY - start.y) > SLOP) cancel();
  };

  // A press that opened the sheet must not also land as a click: These rows are
  // links (a thread card) or move the keyboard cursor (a bubble), and the sheet's
  // own overlay is now in front of both. preventDefault covers the browsers that
  // honour it on touchend, swallowCompatClick covers the rest.
  const onTouchEnd = (e: React.TouchEvent) => {
    cancel();
    if (fired.current) { e.preventDefault(); swallowCompatClick(); }
  };

  if (!on) return {};
  return {
    onTouchStart,
    onTouchMove,
    onTouchEnd,
    onTouchCancel: cancel,
    // Android fires this on hold, which would put the browser's own menu over
    // ours. Suppressing it also stops the iOS link callout and the text
    // selection that a hold otherwise starts.
    onContextMenu: (e: React.MouseEvent) => e.preventDefault(),
    style: { WebkitTouchCallout: "none", userSelect: "none" } as React.CSSProperties,
  };
}

import { useRef, useState, type ReactNode } from "react";
import { useDrag } from "@use-gesture/react";
import { IconAlarmSnooze, IconArchive, IconArrowBackUp } from "@tabler/icons-react";

// Touch-only swipe actions around a row. Dragging past a commit threshold (or a
// quick flick) reveals the action's icon on the side the drag came from and
// fires it: The same handlers the keyboard shortcuts call, so a swipe goes
// through the same confirmations. A tap passes through to whatever is inside
// (filterTaps). Disabled on non-touch pointers, where it renders the row
// untouched (desktop reveals its buttons on hover instead).

const COMMIT_FRACTION = 0.35; // of row width
const FLICK_VELOCITY = 0.5; // px/ms
const SNAP_MS = 200;
const EXIT_MS = 200;

export type SwipeAction = {
  icon: ReactNode;
  // Mantine colour vars: The light one paints the track behind the row, the
  // filled one the icon on it.
  bg: string;
  fg: string;
  onAct: () => void;
  // The row is leaving the list (done, snooze): Fly it out, then act. Actions
  // that leave the row where it is (reply) snap back and fire straight away.
  exit?: boolean;
};

export const doneSwipe = (onAct: () => void): SwipeAction => ({
  icon: <IconArchive size={26} />,
  bg: "var(--mantine-color-green-light)",
  fg: "var(--mantine-color-green-filled)",
  exit: true,
  onAct,
});

export const snoozeSwipe = (onAct: () => void): SwipeAction => ({
  icon: <IconAlarmSnooze size={26} />,
  bg: "var(--mantine-color-violet-light)",
  fg: "var(--mantine-color-violet-filled)",
  exit: true,
  onAct,
});

export const replySwipe = (onAct: () => void): SwipeAction => ({
  icon: <IconArrowBackUp size={26} />,
  bg: "var(--ut-chip-2)",
  fg: "var(--ut-muted)",
  onAct,
});

export function SwipeActions({
  enabled,
  right,
  left,
  children,
}: {
  enabled: boolean;
  // Revealed by dragging that way: Right is the one you reach for, so it holds
  // the action each surface leads with (done, everywhere it exists).
  right?: SwipeAction;
  left?: SwipeAction;
  children: ReactNode;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [dx, setDx] = useState(0);
  const [animating, setAnimating] = useState(false);

  const bind = useDrag(
    ({ active, movement: [mx], velocity: [vx], direction: [dirx], last }) => {
      const width = containerRef.current?.offsetWidth ?? 320;
      const commit = width * COMMIT_FRACTION;

      if (active) {
        setAnimating(false);
        // Clamp to the directions that actually have an action.
        setDx(Math.max(left ? -width : 0, Math.min(right ? width : 0, mx)));
        return;
      }
      if (!last) return;

      const flick = vx > FLICK_VELOCITY;
      const fire = (a: SwipeAction, sign: number) => {
        if (!a.exit) {
          setDx(0);
          a.onAct();
          return;
        }
        setDx(sign * width * 1.2);
        window.setTimeout(a.onAct, EXIT_MS);
      };

      setAnimating(true);
      if (right && (mx > commit || (flick && dirx > 0 && mx > 8))) fire(right, 1);
      else if (left && (mx < -commit || (flick && dirx < 0 && mx < -8))) fire(left, -1);
      else setDx(0); // snap back, no action
    },
    { axis: "x", filterTaps: true, enabled, pointer: { touch: true } },
  );

  if (!enabled) return <>{children}</>;

  const width = containerRef.current?.offsetWidth ?? 320;
  const progress = Math.min(1, Math.abs(dx) / (width * COMMIT_FRACTION));
  const action = dx > 0 ? right : left;

  return (
    <div
      ref={containerRef}
      style={{
        position: "relative",
        // Only while the row is off its mark: At rest this would clip the
        // keyboard cursor's ring, which sits outside the row's own box.
        overflow: dx === 0 ? undefined : "hidden",
        borderRadius: "var(--mantine-radius-md)",
      }}
    >
      {dx !== 0 && action && (
        <div
          aria-hidden
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: dx > 0 ? "flex-start" : "flex-end",
            gap: 8,
            padding: "0 24px",
            borderRadius: "var(--mantine-radius-md)",
            background: action.bg,
            color: action.fg,
            opacity: 0.4 + 0.6 * progress,
          }}
        >
          {action.icon}
        </div>
      )}
      <div
        {...bind()}
        style={{
          transform: `translateX(${dx}px)`,
          transition: animating ? `transform ${SNAP_MS}ms ease-out` : "none",
          touchAction: "pan-y",
        }}
      >
        {children}
      </div>
    </div>
  );
}

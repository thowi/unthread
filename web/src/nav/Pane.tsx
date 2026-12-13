import {
  createContext, useContext, useEffect, useLayoutEffect, useRef,
  type CSSProperties, type ReactNode, type RefObject,
} from "react";

// One independently-scrolling column of the shell (the design port, stage 2).
//
// Two lists can now be on screen at once: The chat list beside an open
// conversation, which breaks two things the app got for free while it was a
// single scrolling page: A list could claim the keyboard just by being mounted,
// and "scroll" meant the window. `active` says which column owns j/k/Enter;
// `scrollRef` is the element that actually scrolls.
type PaneCtx = { active: boolean; scrollRef: RefObject<HTMLDivElement | null> };

// Rendered outside a pane, a list IS the only thing on screen and scrolls the
// window: The behaviour before the split, and what a bare test render gets.
const NO_PANE: PaneCtx = { active: true, scrollRef: { current: null } };

const Ctx = createContext<PaneCtx>(NO_PANE);

export function usePane() {
  return useContext(Ctx);
}

// The keyboard cursor is INVISIBLE in the pane that isn't driving it. Every
// focus treatment in the app draws itself from these two tokens, so blanking
// them here is the whole of it: The cursor's index is untouched, and coming
// back to this pane shows it again exactly where it was.
//
// This used to be a muted grey ring instead, on the grounds that the list beside
// an open conversation is still saying which chat that is. In use it cost more
// than it gave: two rings on screen at once, and the quieter one reads as "the
// keyboard is over there" often enough to send you pressing j in the wrong
// column. One ring, and it always means the same thing.
const RESTING: CSSProperties = {
  "--ut-ring": "transparent",
  "--ut-ring-soft": "transparent",
} as CSSProperties;

// scrollTop per key. Module-level so it survives the pane unmounting (below the
// breakpoint the shell swaps one column for the other rather than keeping both),
// and resets on a full reload: The same lifetime as useListNav's cursor memory.
const scrollMemory = new Map<string, number>();

type Props = {
  active: boolean;
  // What this pane is showing, so coming back to the same thing lands where you
  // left it: The list pane keys on its view, the main pane on its route.
  scrollKey: string;
  // Sits above the scroll area and inside the pane: It must not scroll away,
  // and it must not span the other pane either.
  head?: ReactNode;
  style?: CSSProperties;
  children: ReactNode;
};

export function Pane({ active, scrollKey, head, style, children }: Props) {
  const scrollRef = useRef<HTMLDivElement>(null);

  // Save and restore in the SAME effect. Split across two, the restore for the
  // incoming key runs before the outgoing key's cleanup can read scrollTop, and
  // every key ends up remembering the position of the one that replaced it.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTop = scrollMemory.get(scrollKey) ?? 0;
    const save = () => scrollMemory.set(scrollKey, el.scrollTop);
    el.addEventListener("scroll", save, { passive: true });
    return () => {
      save();
      el.removeEventListener("scroll", save);
    };
  }, [scrollKey]);

  // The active pane also takes the BROWSER's focus, not just ours. PageUp/Down,
  // Home/End and Space scroll whatever the browser has focused, and that was
  // nothing: the shell itself doesn't scroll, so those keys did nothing at all.
  //
  // It settles a second thing too. A row you CLICK keeps DOM focus, and Chrome
  // promotes that to :focus-visible the moment you press any key, so the
  // clicked row wore a browser-drawn ring while j/k moved our cursor somewhere
  // else, two focus states at once. Opening it hands focus to the pane and that
  // ring goes with it.
  //
  // Never taken off a text field: `/` and the composer put you in one on
  // purpose, and this runs again on every scrollKey change, which for search
  // results is every keystroke.
  useEffect(() => {
    const el = scrollRef.current;
    if (!active || !el) return;
    const t = document.activeElement as HTMLElement | null;
    if (t?.tagName === "INPUT" || t?.tagName === "TEXTAREA" || t?.isContentEditable) return;
    el.focus({ preventScroll: true });
  }, [active, scrollKey]);

  return (
    <Ctx.Provider value={{ active, scrollRef }}>
      <div
        // Also an attribute, not just the blanked tokens: a card's hover actions
        // are revealed by the cursor too (styles.css), and a rail with no ring
        // under it would read as a second cursor.
        data-resting={active ? undefined : ""}
        style={{
          display: "flex", flexDirection: "column",
          height: "100%", minWidth: 0, overflow: "hidden",
          ...style,
          ...(active ? null : RESTING),
        }}
      >
        {head}
        <div
          ref={scrollRef}
          // Focusable only from script (never in the tab order), and it draws no
          // ring of its own: The pane is already saying which column is active,
          // and a second outline around the whole thing is the noise this is
          // meant to remove.
          tabIndex={-1}
          style={{
            flex: 1, minHeight: 0, outline: "none",
            overflowY: "auto", overflowX: "hidden",
          }}
        >
          {children}
        </div>
      </div>
    </Ctx.Provider>
  );
}

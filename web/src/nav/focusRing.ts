import type { CSSProperties } from "react";

// The keyboard-cursor highlight for a focused list item: An accent ring, offset
// so it reads as an edge around the item rather than a border drawn on it, and
// costing no layout either way.
//
// MessageBubble rings itself instead of calling this, and has to: A bubble of
// mine IS the accent, so the ring has to step off it (--ut-ring-soft, a lighter
// mix) to stay visible. Same idea, different ground.
//
// The colour comes from --ut-ring rather than the accent directly: The pane
// this renders in blanks it while the OTHER pane owns the keyboard, so exactly
// one cursor is ever on screen (see nav/Pane).
export function focusRing(focused: boolean): CSSProperties {
  return focused ? { outline: "2px solid var(--ut-ring)", outlineOffset: 2 } : {};
}

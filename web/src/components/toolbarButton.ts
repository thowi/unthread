/** The frame every header icon button wears: Back, snooze, mute, done, and the
 *  app menu. One look for all of them, because they sit at the same level and
 *  should read as one row rather than as a menu button next to some faint hover
 *  affordances. 34px is a comfortable mouse target, and the border is what makes
 *  a header button findable without hovering for it. */
export const TOOLBAR_BTN = { radius: "md", size: "lg", variant: "default" } as const;

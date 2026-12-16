// Sticky chrome floats over its scroller: The conversation header and composer,
// the chat list's filter chips. scrollIntoView knows nothing about it and parks
// a row underneath, so the j/k cursor scrolls itself: Mark the chrome with
// data-nav-inset="top"/"bottom" and the row lands in the strip between.
//
// A section heading is no row, so the cursor never stops on it: Mark it with
// data-nav-heading, the index of the row below it, and it scrolls in with that
// row.

const PAD = 12;

function inset(root: ParentNode, edge: "top" | "bottom"): number {
  return root.querySelector<HTMLElement>(`[data-nav-inset="${edge}"]`)?.offsetHeight ?? 0;
}

/** Is `el` already whole inside that strip? What tells a repositioning it has
 *  nothing to do: No PAD here, since being clear of the chrome is the test, not
 *  being comfortably placed. */
export function rowIsClear(el: HTMLElement, scroller: HTMLElement | null): boolean {
  const root: ParentNode = scroller ?? document;
  const view = scroller?.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  return r.top >= (view?.top ?? 0) + inset(root, "top")
    && r.bottom <= (view?.bottom ?? window.innerHeight) - inset(root, "bottom");
}

/** Scroll `el` into the uncovered strip of `scroller` (the window when null) by
 *  the smallest amount that gets it fully there. A row taller than the strip
 *  gets its TOP edge: It is read from the top, and the bottom is where the
 *  scroll can continue. */
export function scrollRowIntoView(el: HTMLElement, scroller: HTMLElement | null) {
  const root: ParentNode = scroller ?? document;
  const view = scroller?.getBoundingClientRect();
  const top = (view?.top ?? 0) + inset(root, "top") + PAD;
  const bottom = (view?.bottom ?? window.innerHeight) - inset(root, "bottom") - PAD;
  const r = el.getBoundingClientRect();
  const heading = root.querySelector(`[data-nav-heading="${el.dataset.navIndex}"]`);
  const rTop = heading?.getBoundingClientRect().top ?? r.top;

  let by = r.bottom > bottom ? r.bottom - bottom : 0;
  if (rTop - by < top) by = rTop - top;
  if (Math.round(by) === 0) return;
  (scroller ?? window).scrollBy({ top: by });
}

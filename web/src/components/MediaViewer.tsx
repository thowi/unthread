import {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState,
} from "react";
import { ActionIcon, Box, Portal, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useDrag } from "@use-gesture/react";
import {
  IconChevronLeft, IconChevronRight, IconX,
} from "@tabler/icons-react";
import { cleanBody, MessageOut } from "../api/client";
import { imageAlt, mediaSrc, mediaState } from "../lib/media";

// A full-screen media lightbox shared by every message list (thread, chat, saved).
// Click a photo/video, or press Enter on one with the keyboard cursor (see
// openRef): To open it large, and Enter again to close it. ←/→ step through all
// the media in that list, Esc closes too. On a touch screen a horizontal swipe
// does the stepping instead, since there are no arrow keys to reach for.
// Rendered as a Portal overlay (not a Mantine Modal) so it is present in the DOM
// ONLY while open: It carries role="dialog", so KeyNav goes inert behind it (its
// list shortcuts don't fire) and its Esc branch defers to us, while a closed
// viewer leaves no dialog node, keeping normal nav intact. We own the keys:
// Esc/Enter close, ←/→ page (capture phase, so they never reach a list).

// Swipe thresholds, in the shape nav/SwipeActions uses for a row. A little
// easier to commit than that one: Paging is cheap and reversible.
const COMMIT_FRACTION = 0.3; // of screen width
const FLICK_VELOCITY = 0.5; // px/ms
const SNAP_MS = 180;
const CLICK_AFTER_SWIPE_MS = 400; // a swipe's trailing click, not a tap

type Kind = "image" | "video";
type MediaItem = { msgId: number; url: string; kind: Kind; alt: string; caption: string };

type Ctx = { open: (msgId: number) => void; has: (msgId: number) => boolean };
const MediaViewerCtx = createContext<Ctx>({ open: () => {}, has: () => false });
export const useMediaViewer = () => useContext(MediaViewerCtx);

// Which messages the viewer can show: Servable image/video only (audio and files
// aren't visual: They stay inline).
function kindOf(m: MessageOut): Kind | null {
  const kind = mediaState(m).kind;
  return kind === "image" || kind === "video" ? kind : null;
}

export function MediaViewerProvider({
  messages, openRef, children,
}: {
  messages: MessageOut[];
  // Lets the PAGE open the viewer, which context can't do: the page sits above
  // this provider (it owns the keyboard cursor), so it can't consume the context
  // it renders. Filled with `open` while mounted: Enter on a focused media
  // message calls it. Non-media msg_ids are ignored, so it needs no guard.
  openRef?: React.MutableRefObject<((msgId: number) => void) | null>;
  children: React.ReactNode;
}) {
  const items = useMemo<MediaItem[]>(() => {
    const out: MediaItem[] = [];
    for (const m of messages) {
      const kind = kindOf(m);
      if (kind) {
        out.push({
          msgId: m.msg_id, url: mediaSrc(m), kind,
          alt: imageAlt(m), caption: cleanBody(m.body),
        });
      }
    }
    return out;
  }, [messages]);

  const [idx, setIdx] = useState<number | null>(null);

  const open = useCallback((msgId: number) => {
    const i = items.findIndex((it) => it.msgId === msgId);
    if (i >= 0) setIdx(i);
  }, [items]);
  const has = (msgId: number) => items.some((it) => it.msgId === msgId);
  const close = useCallback(() => setIdx(null), []);
  const step = useCallback((d: number) => {
    setIdx((i) => (i == null ? i
      : Math.min(items.length - 1, Math.max(0, i + d))));
  }, [items.length]);

  // Own the keyboard while open: Esc/Enter close, ←/→ page. Capture phase +
  // stopPropagation so neither the arrows nor Esc reach KeyNav (whose Esc would
  // otherwise navigate "up"). Also lock background scroll for the duration.
  useEffect(() => {
    if (idx == null) return;
    const onKey = (e: KeyboardEvent) => {
      // Enter is the key that opened this, so it closes it again (feedback #1).
      // Not while a control inside has focus, where Enter means "press this".
      const onControl = e.target instanceof HTMLElement
        && !!e.target.closest("a, audio, button, video");
      if (e.key === "Escape" || (e.key === "Enter" && !onControl)) {
        e.preventDefault(); e.stopPropagation(); close();
      }
      else if (e.key === "ArrowLeft") { e.preventDefault(); e.stopPropagation(); step(-1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); e.stopPropagation(); step(1); }
    };
    window.addEventListener("keydown", onKey, true);
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey, true);
      document.body.style.overflow = prevOverflow;
    };
  }, [idx, close, step]);

  useEffect(() => {
    if (!openRef) return;
    openRef.current = open;
    return () => { openRef.current = null; };
  }, [openRef, open]);

  const touch = useMediaQuery("(pointer: coarse)") ?? false;
  // How far the media has followed the finger, and whether it is on its way back.
  const [dx, setDx] = useState(0);
  const [snapping, setSnapping] = useState(false);
  const swipedAt = useRef(0);

  // Swipe to page, the touch screen's ←/→. Bound to the BACKDROP rather than the
  // media: An image is inert, so touches on it bubble up to here, and the dark
  // margins around a picture page too. A video is left out by target, because its
  // controls live in shadow DOM and retarget to the <video>. A drag there is
  // scrubbing, and nothing tells the two apart, so it keeps its whole surface.
  // The margins beside it still page.
  const bind = useDrag(({
    event, first, active, last, tap, cancel,
    movement: [mx], velocity: [vx], direction: [dirx],
  }) => {
    if (first && (event.target as HTMLElement | null)?.tagName === "VIDEO") {
      cancel();
      return;
    }
    const width = window.innerWidth;
    const i = idx ?? 0;
    if (active) {
      setSnapping(false);
      // Clamp at the ends: With nothing to move towards, the media stays put.
      setDx(Math.max(i < items.length - 1 ? -width : 0,
                     Math.min(i > 0 ? width : 0, mx)));
      return;
    }
    if (!last || tap) return;
    swipedAt.current = performance.now();
    const commit = width * COMMIT_FRACTION;
    const flick = vx > FLICK_VELOCITY;
    // Dragging left uncovers what comes next, as on any carousel.
    let d = 0;
    if (mx < -commit || (flick && dirx < 0 && mx < -8)) d = 1;
    else if (mx > commit || (flick && dirx > 0 && mx > 8)) d = -1;
    // Animate the snap back only. A commit swaps the media, and sliding the NEW
    // picture home from where the finger left the old one runs the wrong way.
    setSnapping(d === 0);
    setDx(0);
    if (d) step(d);
  }, {
    axis: "x", enabled: touch && items.length > 1, filterTaps: true,
    pointer: { touch: true },
  });

  const ctx = { open, has };
  const cur = idx == null ? null : items[idx];

  return (
    <MediaViewerCtx.Provider value={ctx}>
      {children}
      {cur && (
        <Portal>
          <Box
            role="dialog"
            aria-modal="true"
            aria-label="Media viewer"
            {...bind()}
            // A swipe ends in a click on the backdrop, which would close the
            // viewer the moment it paged. Ignore clicks for a moment after one.
            // By age rather than a flag the click clears: A swipe often leaves no
            // click at all, and a flag left standing eats the next real tap.
            onClick={() => {
              if (performance.now() - swipedAt.current > CLICK_AFTER_SWIPE_MS) close();
            }}
            style={{
              position: "fixed", inset: 0, zIndex: 1000,
              // A lightbox is conventionally a dark stage in either theme, so the
              // near-black backdrop is deliberate (not a themed surface).
              background: "var(--ut-lightbox)",
              display: "flex", alignItems: "center", justifyContent: "center",
              // The browser must not claim the horizontal drag for itself. Only
              // where we use it: The page behind is scroll-locked either way.
              touchAction: touch && items.length > 1 ? "none" : undefined,
            }}
          >
            {/* Clicking the media itself must not close (only the backdrop does). */}
            <Box
              onClick={(e) => e.stopPropagation()}
              style={{
                display: "flex", maxWidth: "94vw", maxHeight: "94vh",
                transform: dx ? `translateX(${dx}px)` : undefined,
                transition: snapping ? `transform ${SNAP_MS}ms ease-out` : "none",
              }}
            >
              {cur.kind === "image" ? (
                <img
                  key={cur.msgId}
                  src={cur.url}
                  alt={cur.alt}
                  style={{ maxWidth: "94vw", maxHeight: "94vh", objectFit: "contain" }}
                />
              ) : (
                <video
                  key={cur.msgId}
                  src={cur.url}
                  controls
                  autoPlay
                  style={{ maxWidth: "94vw", maxHeight: "94vh" }}
                />
              )}
            </Box>

            <ActionIcon
              variant="filled" color="dark" radius="xl" size="lg"
              aria-label="Close" onClick={close}
              style={{ position: "absolute", top: 12, right: 12 }}
            >
              <IconX size={20} />
            </ActionIcon>

            {items.length > 1 && (
              <Text
                size="sm" c="gray.4"
                style={{ position: "absolute", top: 16, left: 16 }}
              >
                {(idx ?? 0) + 1} / {items.length}
              </Text>
            )}

            {idx! > 0 && (
              <ActionIcon
                variant="filled" color="dark" radius="xl" size="xl"
                aria-label="Previous"
                onClick={(e) => { e.stopPropagation(); step(-1); }}
                style={{ position: "absolute", left: 12, top: "50%", transform: "translateY(-50%)" }}
              >
                <IconChevronLeft size={24} />
              </ActionIcon>
            )}
            {idx! < items.length - 1 && (
              <ActionIcon
                variant="filled" color="dark" radius="xl" size="xl"
                aria-label="Next"
                onClick={(e) => { e.stopPropagation(); step(1); }}
                style={{ position: "absolute", right: 12, top: "50%", transform: "translateY(-50%)" }}
              >
                <IconChevronRight size={24} />
              </ActionIcon>
            )}

            {cur.caption && (
              <Text
                size="sm" c="gray.3" ta="center" lineClamp={3}
                onClick={(e) => e.stopPropagation()}
                style={{
                  position: "absolute", bottom: 16, left: "50%",
                  transform: "translateX(-50%)", maxWidth: "80vw",
                  padding: "6px 12px", borderRadius: "var(--mantine-radius-xs)",
                  background: "var(--ut-lightbox-chip)", whiteSpace: "pre-wrap",
                }}
              >
                {cur.caption}
              </Text>
            )}
          </Box>
        </Portal>
      )}
    </MediaViewerCtx.Provider>
  );
}

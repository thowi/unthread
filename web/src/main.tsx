import React from "react";
import ReactDOM from "react-dom/client";
import { MantineProvider, createTheme, type MantineThemeOverride } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, Navigate, RouterProvider } from "react-router-dom";
// Self-hosted so the app makes no third-party request and still renders offline.
// One variable file covers every weight the design asks for (400-800).
import "@fontsource-variable/plus-jakarta-sans";
import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";
import "./styles.css";

import App from "./App";
import { ACCENTS, useAccent } from "./lib/accent";
import { VIEW_PATHS } from "./nav/views";
import InterestDetailPage from "./pages/InterestDetail";
import ConversationPage from "./pages/Conversation";
import ThreadViewPage from "./pages/ThreadView";
import SearchPage from "./pages/Search";
import PairPage from "./pages/Pair";

// Design tokens from the "Chat App v2" design project (the design port).
// Surfaces live in styles.css as CSS variables, because several of them are fed
// to color-mix() and Mantine's theme object can't express that. What belongs
// here is what Mantine itself resolves: Radii, shadows, type. The brand ramps
// live in lib/accent.

// Mantine reaches past the semantic variables and into these two ramps for
// surfaces, borders and hovers (Input's background is dark-6, its border dark-4),
// so pointing --mantine-color-body at `panel` alone leaves dark mode on Mantine's
// cool greys. These are the design's own neutrals: Ink and the surfaces it sits
// on, flattened to opaque: Laid out on the shade indices Mantine expects:
// 0 text · 2 dimmed · 4 border · 5 hover · 6 inset field · 7 panel · 9 ground.
const DARK = [
  "#ece8e3", "#d6d1cb", "#95918e", "#6b6763", "#3f3d3a",
  "#2e2b28", "#222020", "#1c1a18", "#171514", "#121110",
] as const;
const GRAY = [
  "#faf9f7", "#f4f2ee", "#eceae6", "#e0dedb", "#cbc8c5",
  "#b4b3b2", "#868483", "#605e5c", "#403e3c", "#23201d",
] as const;

const base = createTheme({
  colors: { dark: [...DARK], gray: [...GRAY] },
  primaryColor: "brand",
  primaryShade: { light: 6, dark: 5 },
  fontFamily: '"Plus Jakarta Sans Variable", system-ui, sans-serif',
  headings: { fontFamily: '"Plus Jakarta Sans Variable", system-ui, sans-serif', fontWeight: "700" },
  // Base 15px, not 16: The design's scale, expressed in rem so zoom still works.
  fontSizes: {
    xs: "0.71875rem", sm: "0.8125rem", md: "0.9375rem",
    lg: "1.0625rem", xl: "1.1875rem",
  },
  // bubble 20 · rows/cards 16 · badges/pills 11 · avatars are 50% at the call site.
  radius: { xs: "8px", sm: "11px", md: "16px", lg: "20px", xl: "24px" },
  defaultRadius: "md",
  // A 4pt grid, declared rather than inherited: Mantine's default starts at 10
  // and the app's own raw numbers cluster on 4/6/8, so `xs` and a hand-written 8
  // were two rulers that never lined up. In rem, like the type, so a zoomed page
  // scales its gaps with its text.
  //
  // BELOW 8 the grid stops and a 2px step takes over (2/4/6). Those are optical
  // corrections inside a bubble: The gap under a reaction pill, the lift on a
  // timestamp, and rounding them to 4 is visible where the grid is not.
  spacing: {
    xs: "0.5rem", sm: "0.75rem", md: "1rem", lg: "1.5rem", xl: "2rem",
  },
  // Indirected through CSS variables because the design's shadows differ between
  // schemes and a theme value is resolved once, at build time.
  shadows: {
    xs: "var(--ut-shadow-s)", sm: "var(--ut-shadow-s)", md: "var(--ut-shadow-m)",
    lg: "var(--ut-shadow-l)", xl: "var(--ut-shadow-l)",
  },
});
const queryClient = new QueryClient({
  // Refetch when the tab/window regains focus so data isn't stale after you've
  // been away, but debounced by staleTime: A focus only refetches a query
  // that's already older than 60s, so quick tab flips are free while a real
  // return (>60s) refreshes. refetchOnReconnect (default on) covers wake-from-
  // sleep / network drops the same way.
  defaultOptions: { queries: { staleTime: 60_000, refetchOnWindowFocus: true } },
});

const router = createBrowserRouter([
  {
    path: "/",
    element: <App />,
    children: [
      { index: true, element: <Navigate to="/chats" replace /> },
      // A route here fills the MAIN pane. The view paths carry no element of
      // their own: the shell mounts each view's list in the list pane, so that
      // it survives drilling into one of its rows (see nav/views).
      ...VIEW_PATHS.map((p) => ({ path: p.slice(1) })),
      // Both paths open the same conversation. /messages was the un-threaded
      // chat's drill-down before stage 4 gave every chat the same feed; it stays
      // so links minted then still land.
      { path: "chats/:chatId", element: <ConversationPage /> },
      { path: "chats/:chatId/messages", element: <ConversationPage /> },
      { path: "threads/:id", element: <ThreadViewPage /> },
      // Topics was retired. Its clustering now only feeds interest
      // suggestions. Redirect rather than 404 so old bookmarks land somewhere.
      { path: "topics", element: <Navigate to="/interests" replace /> },
      { path: "topics/:id", element: <Navigate to="/interests" replace /> },
      { path: "interests/:id", element: <InterestDetailPage /> },
      { path: "search", element: <SearchPage /> },
      { path: "pair", element: <PairPage /> },
    ],
  },
]);

// One theme per accent, built once, so switching swaps a stable object. Dark
// mode fills from shade 5: Shade 8 on a #121110 ground is a hole, not a button.
const THEMES: Record<string, MantineThemeOverride> = Object.fromEntries(
  Object.entries(ACCENTS).map(([name, { ramp }]) => [
    name,
    { ...base, colors: { ...base.colors, brand: [...ramp] } },
  ]),
);

function Root() {
  const accent = useAccent();
  return (
    <MantineProvider theme={THEMES[accent]} defaultColorScheme="auto">
      {/* Bottom RIGHT, not centre: An undo toast lives for six seconds, and in
          the centre it sits straight on the newest messages you are still
          reading. The corner is out of the reading column in both panes. */}
      <Notifications position="bottom-right" />
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>,
);

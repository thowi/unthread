import { useCallback, useEffect, useRef, useState } from "react";
import {
  Anchor, Button, Center, CloseButton, Group, Modal, Stack, Text, Textarea,
  TextInput, SegmentedControl, Menu, ActionIcon, ThemeIcon, Title, ColorSwatch,
  useMantineColorScheme, useComputedColorScheme,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  IconSearch, IconKeyboard, IconMenu2, IconSun, IconMoon, IconDeviceMobile,
  IconBell, IconBellOff, IconBellRinging, IconBulb, IconMessageCircle, IconCheck,
} from "@tabler/icons-react";
import { useMutation, useQuery, keepPreviousData } from "@tanstack/react-query";
import { Link, Outlet, useLocation, useNavigate } from "react-router-dom";
import { api } from "./api/client";
import { KeyNavProvider, keepsPane, useKeyNav } from "./nav/KeyNav";
import { Pane } from "./nav/Pane";
import { VIEWS, VIEW_PATHS, type ViewName } from "./nav/views";
import { readOrigin } from "./nav/origin";
import { searchHref } from "./lib/search";
import { TOOLBAR_BTN } from "./components/toolbarButton";
import ChatResultsPage from "./pages/ChatResults";
import { setFaviconBadge } from "./lib/favicon";
import { ACCENTS, type Accent, setAccent, useAccent } from "./lib/accent";
import { useLiveEvents } from "./lib/useLiveEvents";
import { CreditsNotice } from "./components/CreditsNotice";
import { HeldSends } from "./components/HeldSends";
import { OfflineOverlay } from "./components/OfflineOverlay";
import {
  useNotificationRoute, useNotify, useNotifyClear, useNotifyEnabled,
  requestNotifyPermission, unsubscribePush,
} from "./lib/useNotify";
import { useArchivedView } from "./lib/usePersisted";

// The design's single breakpoint. Below it a phone can't hold a 320px list
// beside a conversation without cramping both, so the drill-down replaces the
// list instead of sitting next to it.
const DESKTOP = "(min-width: 900px)";

// Search runs while you type, this long after you stop. Long enough that a word
// is one query rather than six, short enough that the results feel like they are
// following the box.
const SEARCH_DEBOUNCE_MS = 250;

// …but only from the second character. One letter matches a large fraction of a
// half-million-message index, and the count that comes back with it is a scan of
// all of it: A lot of work for a query nobody meant yet. Enter still runs
// whatever you typed.
const SEARCH_MIN_CHARS = 2;

export default function App() {
  return (
    <KeyNavProvider>
      <Shell />
    </KeyNavProvider>
  );
}

// Which primary view the current route belongs to (detail routes fall under
// their list: /threads/* under Chats). "search" isn't a segment (the search
// bar navigates there), so on that route the control shows nothing selected.
//
// `state` is the history entry's link state, which is where a thread opened from
// somewhere other than Chats carries its origin (see nav/origin). Without it,
// drilling into a hit moved the toggle to Chats, announcing you had left
// Interests when you had only opened one of its results.
function viewOf(
  pathname: string, state: unknown,
): ViewName | "search" {
  if (readOrigin(state)?.startsWith("/interests")) return "interests";
  if (pathname.startsWith("/interests")) return "interests";
  if (pathname.startsWith("/search")) return "search";
  if (pathname.startsWith("/saved")) return "saved";
  if (pathname.startsWith("/snoozed")) return "snoozed";
  // Reached from the overflow menu, so no tab is its home: Like /search, the
  // control shows nothing selected rather than falsely highlighting Chats.
  if (pathname.startsWith("/muted")) return "muted";
  return "chats";
}

// The All lens (the chat list's third chip, "Archived" elsewhere until their own
// stage) is app-global and every list obeys it, so a list filtered by
// it is indistinguishable from a genuinely quiet one: The failure mode is
// reading an archive as today's inbox and concluding nothing happened. The
// per-list switch is not enough: It sits below the fold on a drilled-in page,
// and it only says what THIS list is doing. This says it from every route, and
// gets you out in one click from wherever you noticed. It spans BOTH panes:
// the lens applies to whatever either of them is showing.
function ArchivedBanner({ onExit }: { onExit: () => void }) {
  return (
    <Group
      h={32} px="md" gap="xs" justify="center"
      bg="var(--mantine-color-yellow-light)"
      style={{ flex: "none" }}
    >
      <Text size="xs" fw={600}>Showing done</Text>
      <Anchor component="button" type="button" size="xs" onClick={onExit}>
        back to open
      </Anchor>
    </Group>
  );
}

// The main pane with nothing open. Desktop only: Below the breakpoint the list
// is the whole screen, so there is no empty half to explain. The wording is the
// view's own (nav/views): three of them fill this pane, two never do.
function EmptyPane({ title, body }: { title: string; body: string }) {
  return (
    <Center h="100%" p="xl">
      <Stack align="center" gap="xs" maw={290}>
        <ThemeIcon size={64} radius="lg" variant="light" color="brand" mb="xs">
          <IconMessageCircle size={28} stroke={1.9} />
        </ThemeIcon>
        <Title order={3}>{title}</Title>
        <Text size="sm" c="dimmed" ta="center">
          Press <b>j</b> / <b>k</b> to {body}. Press <b>?</b> for every shortcut.
        </Text>
      </Stack>
    </Center>
  );
}

// Whatever I want changed about the app, typed where I noticed it. The route is
// recorded with the note and shown here, so it is clear the screen is part of
// what gets filed: A gripe about a cramped list is only actionable with it.
//
// No list, no edit, no delete: the pile is read at a keyboard with `ut feedback`,
// which is where anything is done about it anyway. The one gesture here is
// getting the thought out of the way.
function FeedbackModal({ opened, onClose, where, onSubmit }: {
  opened: boolean;
  onClose: () => void;
  where: string;
  onSubmit: (note: string) => void;
}) {
  const [note, setNote] = useState("");
  const submit = () => {
    onSubmit(note.trim());
    setNote("");
    onClose();
  };

  return (
    <Modal opened={opened} onClose={onClose} title="Feedback" size="md" centered>
      <Stack>
        <Textarea
          label="What would you change?"
          description={`An idea, a gripe, anything. Filed against ${where}.`}
          placeholder="The date on a thread card is too quiet to scan."
          autosize
          minRows={3}
          value={note}
          onChange={(e) => setNote(e.currentTarget.value)}
          data-autofocus
        />
        <Group justify="flex-end">
          <Button variant="subtle" onClick={onClose}>Cancel</Button>
          <Button onClick={submit} disabled={!note.trim()}>Send</Button>
        </Group>
      </Stack>
    </Modal>
  );
}

function Shell() {
  const notify = useNotify();
  const clearNotifications = useNotifyClear();
  useNotificationRoute(); // a click on one lands here, in this window
  // SSE push: Refetch live content, notify on arrivals, and drop the
  // notifications for whatever was archived or snoozed, here or elsewhere.
  useLiveEvents(notify, clearNotifications);
  const [notifyOn, setNotifyOn] = useNotifyEnabled();
  const { data: stats } = useQuery({ queryKey: ["stats"], queryFn: api.stats });
  // Shares the cache with the Chats page. Used only for the unread-threads
  // favicon badge, so a light background refetch is fine.
  const { data: chatData } = useQuery({
    queryKey: ["chats"], queryFn: () => api.chats(), placeholderData: keepPreviousData,
  });
  // Per-view item counts for the switcher's badges. Every triage action and the
  // SSE bump invalidate ["counts"], so a badge follows its list within a beat.
  const { data: counts } = useQuery({ queryKey: ["counts"], queryFn: api.counts });
  const navigate = useNavigate();
  const location = useLocation();
  const { searchRef, pane, setPane, setSplit, setListPath } = useKeyNav();
  const { setColorScheme } = useMantineColorScheme();
  const isDark = useComputedColorScheme("light") === "dark";
  const accent = useAccent();
  // Read the match on the FIRST render, not in an effect: The shell picks its
  // whole layout from this, and deferring it mounts the mobile column and then
  // throws it away: Remounting every list on a desktop load.
  const desktop =
    useMediaQuery(DESKTOP, true, { getInitialValueInEffect: false }) ?? true;
  const [showArchived, setShowArchived] = useArchivedView();

  const unreadGroups = (chatData?.chats ?? []).filter((c) => c.n_threads > 0).length;
  useEffect(() => { setFaviconBadge(unreadGroups); }, [unreadGroups]);

  // The query, and the box that shows it. The box is controlled so the two can't
  // disagree: An uncontrolled input only ever reflects typing, so a deep link, a
  // reload or a back step landed on /search?q=… with results on screen and an
  // empty box above them.
  //
  // `?q=` is read from ANY route, not just /search: it rides along into a chat
  // opened from a hit (lib/search), which is what keeps the results in the list
  // pane while you read one, so it is still describing the screen there.
  const urlQuery = new URLSearchParams(location.search).get("q") ?? "";
  const [query, setQuery] = useState(urlQuery);
  // The last query THIS box put in the URL. Typing writes to the URL on a delay
  // now, so the two are briefly out of step by design, and without knowing which
  // way round that is, the sync below fights the typing: The navigation for
  // "hell" arrives while you are already on "hello" and puts the box back.
  const wrote = useRef(urlQuery);
  // Follow the URL where it moved on its own: A deep link, Back, a hit opened
  // with its `?q=` riding along. Never where this box moved it.
  useEffect(() => {
    if (urlQuery !== wrote.current) {
      wrote.current = urlQuery;
      setQuery(urlQuery);
    }
  }, [urlQuery]);
  const q = urlQuery.trim();

  const view = viewOf(location.pathname, location.state);
  // Which view's list belongs in the list pane. Search keeps the chat list
  // there: The query filters it while the hits fill the main pane (stage 6).
  const listView: ViewName = view === "search" ? "chats" : view;
  const { list: ListPage, empty } = VIEWS[listView];
  // A bare view path (/chats, /saved, …) has nothing to put in the main pane.
  const isViewPath = VIEW_PATHS.includes(location.pathname);

  // The hamburger's Feedback item. Nothing on screen changes when one is filed;
  // it is a note to myself, read later with `ut feedback`.
  //
  // `here` is the route the note is about, decoded: the router percent-encodes a
  // chat id, and `/chats/gigs%40g.us` is exact but unreadable in the dialog and
  // in `ut feedback`. The raw string back if it somehow isn't valid encoding.
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const path = `${location.pathname}${location.search}`;
  let here = path;
  try { here = decodeURIComponent(path); } catch { /* keep the raw path */ }
  const feedback = useMutation({
    mutationFn: (note: string) => api.appFeedback(note, here, view),
    onSuccess: () => notifications.show({
      message: "Noted, thanks", autoClose: 2000 }),
    onError: () => notifications.show({
      color: "red", message: "Couldn't save that", autoClose: 2500 }),
  });

  // Only one pane below the breakpoint, and it shows the drill-down when there
  // is one. The main pane is therefore desktop-only, and it can own the keyboard
  // only when it holds something other than the empty state: Within that, ←/→
  // move the keyboard between the two columns (see nav/KeyNav).
  const split = desktop && !isViewPath;
  const mainActive = split && pane === "main";
  useEffect(() => { setSplit(split); }, [split, setSplit]);
  // Which view's list is beside the main pane, so ← knows whether "up" is the
  // list already on screen (hand the keyboard over) or a page that has to be
  // navigated to. A query fills that pane with chat results instead, which is no
  // view's list, so nothing can match it.
  const listPath = q ? null : VIEWS[listView].path;
  useEffect(() => { setListPath(listPath); }, [listPath, setListPath]);
  // Opening something puts the keyboard in it, which is what you asked for by
  // opening it: Including after ←, which is the only way pane goes back to
  // "list". Keyed on the route, so it fires on the navigation and not on the
  // arrow that preceded it. A navigation the list made on its own (marking the
  // open chat done moves on to the next) leaves the keyboard where it is.
  useEffect(() => {
    if (!keepsPane(location.state)) setPane("main");
  }, [location.pathname, setPane]);
  // Below the breakpoint this pane carries the drill-down instead of the list.
  // /search is the exception: On a phone search IS the chat results, so the pane
  // keeps showing a list and the message hits (the main pane's half) never
  // appear: One bar, one scope down here (the design port, stage 6).
  const listShowsList = desktop || isViewPath || view === "search";
  const listContent = listShowsList
    ? (q ? <ChatResultsPage desktop={desktop} /> : <ListPage />)
    : <Outlet />;

  // Clearing drops the query but not your place: From /search there is nowhere
  // to stay, so it falls back to Chats. From a chat opened out of a hit it keeps
  // the chat and only lets the list pane go back to being the chat list.
  const clearSearch = useCallback(() => {
    setQuery("");
    wrote.current = "";
    const rest = new URLSearchParams(location.search);
    rest.delete("q");
    const s = rest.toString();
    navigate(
      view === "search" ? "/chats" : `${location.pathname}${s ? `?${s}` : ""}`,
      { replace: true });
  }, [location.pathname, location.search, navigate, view]);

  // Type, and the results follow. The URL is still what holds the query: A
  // result stays a link you can send someone, and both panes keep reading it
  // from one place, so this only changes what writes to it, and when.
  //
  // Refining an existing query REPLACES: Every keystroke was a history entry
  // otherwise, and Back would walk the word backwards a letter at a time instead
  // of leaving search. Opening search is the one push.
  useEffect(() => {
    const next = query.trim();
    if (next === q) return;
    // Emptying the box puts the list back, same as the ×: The way out of search
    // is to delete it. Between empty and SEARCH_MIN_CHARS nothing happens, so
    // the last results stay up for the stroke it takes to type the next letter.
    if (next && next.length < SEARCH_MIN_CHARS) return;
    const t = setTimeout(() => {
      if (!next) return clearSearch();
      wrote.current = next;
      navigate(searchHref(next), { replace: q !== "" });
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [query, q, navigate, clearSearch]);

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const next = query.trim();
    wrote.current = next;
    if (next) navigate(searchHref(next), { replace: q !== "" });
    else clearSearch();
    // Drop focus so j/k (and the other list shortcuts) drive the results instead
    // of typing into the box.
    searchRef.current?.blur();
  };

  const head = (
    <Stack
      gap="xs" p="md" pb="sm"
      style={{ flex: "none", borderBottom: "1px solid var(--ut-line)" }}
    >
      {/* Row 1: View toggle + overflow menu (app name removed to save width,
          the icon in the tab carries the brand). */}
      <Group gap="xs" wrap="nowrap" justify="space-between">
        <SegmentedControl
          // A phone gives this pane 375px, so the four labels plus their counts
          // only fit at the smallest size: Sized for the narrowest case, not
          // for the desktop pane.
          size="xs"
          value={view}
          onChange={(v) => navigate(`/${v}`)}
          // Each label navigates on click so that clicking the ALREADY-selected
          // view from a drill-down (e.g. "Chats" while in a chat) still returns
          // to its overview: Mantine's onChange doesn't fire for the active
          // value, so it can't carry that case alone.
          // A zero count renders as nothing rather than "0": An empty view
          // needs no badge, and the labels stay narrow on a phone.
          data={[
            ["chats", "Chats", counts?.chats],
            ["interests", "Interests", counts?.interests],
            ["saved", "Saved", counts?.saved],
            ["snoozed", "Snoozed", counts?.snoozed],
          ].map(([value, label, n]) => ({
            value: value as string,
            label: (
              <span onClick={() => navigate(`/${value}`)}>
                {label}
                {n ? <Text span c="dimmed" size="xs"> {n}</Text> : null}
              </span>
            ),
          }))}
        />
        <Menu shadow="md" position="bottom-end" width={210}>
          <Menu.Target>
            <ActionIcon {...TOOLBAR_BTN} aria-label="Menu">
              <IconMenu2 size={18} />
            </ActionIcon>
          </Menu.Target>
          <Menu.Dropdown>
            {/* Not a switcher tab: Muting is rare, and the four tabs already
                overflow a 375px phone. */}
            <Menu.Item
              component={Link}
              to="/muted"
              leftSection={<IconBellOff size={16} />}
              rightSection={counts?.muted
                ? <Text span c="dimmed" size="xs">{counts.muted}</Text>
                : null}
            >
              Muted threads
            </Menu.Item>
            {/* Off by default, and the browser is asked only when it is turned
                ON: A permission prompt on first load is the thing every site
                does and nobody grants. A refused prompt can't be re-asked from
                script, so the switch has to stay off rather than lie. */}
            <Menu.Item
              leftSection={notifyOn
                ? <IconBellRinging size={16} /> : <IconBell size={16} />}
              onClick={async () => {
                if (notifyOn) {
                  void unsubscribePush();
                  return setNotifyOn(false);
                }
                if (await requestNotifyPermission()) setNotifyOn(true);
                else notifications.show({
                  color: "yellow",
                  message: "Your browser is blocking notifications for this site",
                });
              }}
            >
              {notifyOn ? "Notifications on" : "Notify me"}
            </Menu.Item>
            <Menu.Divider />
            <Menu.Item
              leftSection={<IconKeyboard size={16} />}
              onClick={() =>
                window.dispatchEvent(new KeyboardEvent("keydown", { key: "?" }))
              }
            >
              Keyboard shortcuts
            </Menu.Item>
            <Menu.Item
              leftSection={<IconBulb size={16} />}
              onClick={() => setFeedbackOpen(true)}
            >
              Feedback
            </Menu.Item>
            <Menu.Item
              leftSection={isDark ? <IconSun size={16} /> : <IconMoon size={16} />}
              onClick={() => setColorScheme(isDark ? "light" : "dark")}
            >
              {isDark ? "Light mode" : "Dark mode"}
            </Menu.Item>
            <Group gap="xs" px="sm" py={6} role="radiogroup" aria-label="Accent color">
              {(Object.keys(ACCENTS) as Accent[]).map((a) => (
                <ColorSwatch
                  key={a}
                  component="button"
                  color={ACCENTS[a].ramp[isDark ? 5 : 6]}
                  size={22}
                  role="radio"
                  aria-checked={a === accent}
                  aria-label={ACCENTS[a].label}
                  title={ACCENTS[a].label}
                  onClick={() => setAccent(a)}
                  style={{ color: "#fff", cursor: "pointer" }}
                >
                  {a === accent && <IconCheck size={14} />}
                </ColorSwatch>
              ))}
            </Group>
            {/* The /pair page (an SPA route behind this same login) renders the
                bridge's live QR device-linking flow. A rare admin action,
                (re)link the headless capture device; it shows a "not in pairing
                mode" notice when the bridge is already linked. */}
            <Menu.Item
              component={Link}
              to="/pair"
              leftSection={<IconDeviceMobile size={16} />}
            >
              Link WhatsApp device
            </Menu.Item>
            {stats && (
              <>
                <Menu.Divider />
                <Menu.Label>
                  {stats.in_scope_chats} threaded · {stats.threads.toLocaleString()} threads
                  {" · "}{stats.messages.toLocaleString()} messages
                </Menu.Label>
              </>
            )}
          </Menu.Dropdown>
        </Menu>
      </Group>

      {/* Row 2: The one search bar (fills the width, corpus stats live in the
          overflow menu). Submitting navigates to /search, where the panes split
          the query between them. */}
      <form onSubmit={submit}>
        <TextInput
          ref={searchRef}
          value={query}
          onChange={(e) => setQuery(e.currentTarget.value)}
          placeholder="Search all messages…  (press /)"
          leftSection={<IconSearch size={16} />}
          rightSection={query
            ? <CloseButton size="sm" aria-label="Clear search" onClick={clearSearch} />
            : null}
          radius="md"
        />
      </form>
    </Stack>
  );

  return (
    // The shell owns the viewport: Each pane scrolls on its own, so nothing
    // below this point scrolls the window (see nav/Pane).
    <div
      style={{
        display: "flex", flexDirection: "column",
        height: "100dvh", overflow: "hidden",
        background: "var(--ut-ground)",
        paddingBottom: "env(safe-area-inset-bottom, 0px)",
      }}
    >
      {showArchived && <ArchivedBanner onExit={() => setShowArchived(false)} />}
      <div style={{ display: "flex", flex: 1, minHeight: 0 }}>
        <Pane
          active={!mainActive}
          // On a phone this pane also carries the drill-down, and each route
          // then deserves its own remembered position. Results get a key per
          // query, so they don't inherit the chat list's scroll (or each
          // other's).
          scrollKey={
            listShowsList
              ? (q ? `search:${q}` : `view:${listView}`)
              : location.pathname
          }
          head={head}
          style={{
            flex: "none",
            width: desktop ? "clamp(384px, 37vw, 492px)" : "100%",
            background: "var(--ut-panel)",
            borderRight: desktop ? "1px solid var(--ut-line)" : undefined,
          }}
        >
          {/* A list gets its padding from the pane. A drill-down owns its own and
              is mounted BARE, exactly as it is in the main pane: the
              conversation's header and composer have to reach the pane's edges,
              and its `min-height: 100%` only resolves against the scroller. */}
          {listShowsList
            ? <div style={{ padding: "var(--mantine-spacing-md)" }}>{listContent}</div>
            : listContent}
        </Pane>
        {desktop && (
          <Pane active={mainActive} scrollKey={location.pathname} style={{ flex: 1 }}>
            {/* No padding or width cap here: The conversation is full-bleed (its
                header and composer span the pane). The reading routes set their
                own Container. */}
            {isViewPath ? <EmptyPane {...empty} /> : <Outlet />}
          </Pane>
        )}
      </div>
      <OfflineOverlay />
      <HeldSends />
      <CreditsNotice />
      <FeedbackModal
        opened={feedbackOpen}
        onClose={() => setFeedbackOpen(false)}
        where={here}
        onSubmit={(note) => feedback.mutate(note)}
      />
    </div>
  );
}

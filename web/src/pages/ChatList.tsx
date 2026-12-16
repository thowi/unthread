import { Fragment, useCallback, useEffect, useLayoutEffect, useRef } from "react";
import {
  Text, Group, Stack, Loader, Center, Title, UnstyledButton,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import {
  useQuery, useQueryClient, keepPreviousData,
} from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { IconPinFilled } from "@tabler/icons-react";
import { api, ChatCard, ChatPage } from "../api/client";
import { useText } from "../lib/contacts";
import { optimisticEdit } from "../lib/optimistic";
import { useTriageMutation, invalidateTriage, TRIAGE_KEYS } from "../lib/triage";
import { useListNav } from "../nav/useListNav";
import { KEEP_PANE } from "../nav/KeyNav";
import { chatBelow, chatHref, showChatRows, useOpenChatId } from "../nav/openChat";
import { SwipeActions, doneSwipe, snoozeSwipe } from "../nav/SwipeActions";
import { Avatar } from "../components/Avatar";
import { CountPill } from "../components/CountPill";
import { CardActions } from "../components/CardActions";
import { SectionHead } from "../components/SectionHead";
import { useSnooze } from "../lib/useSnooze";
import { usePin } from "../lib/usePin";
import { showUndoable } from "../lib/undo";
import { absDateTime, dayGroup, shortAge, type DayGroup } from "../lib/dates";
import { useNow, useToday } from "../lib/useNow";
import {
  usePersistedBool, useArchivedView, useDraftChats,
} from "../lib/usePersisted";

// The three lenses on the list (the design port): Open is what still wants
// something from you, All adds what you have finished with, New is WhatsApp's
// own unread. They replace the "Unread" and "Archived" switches, and they are
// exactly three of that pair's four states: Archived-and-unread is the one
// nobody ever wanted, so a chip can't ask for it.
type Filter = "Open" | "All" | "New";
const FILTERS: Filter[] = ["Open", "All", "New"];

const NOTHING: Record<Filter, string> = {
  Open: "Nothing open. Everything here is done.",
  All: "No chats yet.",
  New: "Nothing new on WhatsApp.",
};

// One predicate for the rows AND the chip counts, so a chip can never promise a
// number the list then doesn't show.
//
// A pinned chat is always listed: You pinned it to keep it in reach, done or not.
//
// Snoozed chats drop off whatever the lens: They live in the Snoozed view. The
// exception is a threaded chat with a woken thread: Waking one thread, or a new
// message in it, brings the chat back carrying just that thread even while the
// chat-level snooze row is still open.
//
// An unsent draft keeps a chat open, done or not: The reply is unfinished
// business (feedback #24).
function listed(
  c: ChatCard, filter: Filter, drafts: ReadonlySet<string>,
): boolean {
  if (c.pinned) return true;
  if (c.snoozed && !(c.threaded && c.n_threads > 0)) return false;
  if (filter === "All") return true;
  if (filter === "Open" && drafts.has(c.chat_id)) return true;
  // Done: A threaded chat has no thread left awaiting you, an un-threaded one
  // carries the chat-level archive flag.
  if (c.threaded ? c.n_threads === 0 : c.archived) return false;
  return filter === "Open" || c.n_unread > 0;
}

// The sections, in list order. A pinned chat has its own, whatever its age.
type Section = "Pinned" | DayGroup;
const SECTIONS: Section[] = ["Pinned", "Today", "Last 7 days", "Earlier"];

const sectionOf = (c: ChatCard, today: number): Section =>
  c.pinned ? "Pinned" : dayGroup(c.sort_ts, today);

export default function ChatListPage() {
  const [newOnly, setNewOnly] = usePersistedBool("chats:unread", false);
  const [showArchived, setShowArchived] = useArchivedView();
  const touch = useMediaQuery("(pointer: coarse)") ?? false;
  const qc = useQueryClient();
  const navigate = useNavigate();
  // Fetch all in-scope chats (shared ["chats"] cache with the header's favicon
  // badge). The lenses are applied client-side so they stay free of the shared
  // query and need no extra request.
  const { data, isLoading } = useQuery({
    queryKey: ["chats"],
    queryFn: () => api.chats(),
    placeholderData: keepPreviousData,
  });

  // The two persisted booleans ARE the chip: showArchived is app-global (it
  // drives the banner and every other list), so All has to keep using it rather
  // than owning a third flag that could disagree with the banner.
  const filter: Filter = showArchived ? "All" : newOnly ? "New" : "Open";
  const setFilter = (f: Filter) => {
    setShowArchived(f === "All");
    setNewOnly(f === "New");
  };

  const drafts = useDraftChats();
  // Above `all`: React Compiler caches none of the lists below if a hook sits
  // between it and its first `.filter`.
  const today = useToday();
  const all = data?.chats ?? [];
  // The server sorts pinned chats first too. Grouping here as well puts a
  // newly pinned chat on top before the refetch lands.
  const shown = all.filter((c) => listed(c, filter, drafts));
  const chats = SECTIONS.flatMap(
    (s) => shown.filter((c) => sectionOf(c, today) === s));
  const counts = {
    Open: all.filter((c) => listed(c, "Open", drafts)).length,
    All: all.filter((c) => listed(c, "All", drafts)).length,
    New: all.filter((c) => listed(c, "New", drafts)).length,
  };
  const nNew = chats.reduce((n, c) => n + c.n_unread, 0);

  // `e` (or a right-swipe) marks a chat done, with no confirmation: The toast's
  // Undo covers a mistake (feedback #19). A threaded chat archives all its open
  // threads, an un-threaded one the whole chat (until a new message).
  const refreshChats = () => invalidateTriage(qc);
  // Archiving a chat keeps you on this list, so it needs the triage race guard
  // (see useTriageMutation). Optimistically mark the chat archived (and zero a
  // threaded chat's open count) so the lens drops it at once, unless All is on,
  // which keeps it visible as done.
  const archiveChat = useTriageMutation({
    mutationFn: (chatId: string) => api.archiveChat(chatId),
    cancelKeys: [["chats"]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (chatId) => optimisticEdit<ChatPage>(qc, ["chats"], (d) => ({
      ...d,
      chats: d.chats.map((c) =>
        c.chat_id === chatId
          ? { ...c, archived: true, n_threads: 0, n_open: 0 } : c),
    })),
    onDone: (data, chatId) =>
      showUndoable("Chat done", () =>
        api.unarchiveChat(chatId, data.undo_ts).then(refreshChats)),
  });

  // Every chat opens the same conversation now, threaded or not (stage 4).
  const toOf = (c: ChatCard) => `/chats/${encodeURIComponent(c.chat_id)}`;
  // Which chat the other pane is showing, so a row can say so on its own,
  // separately from where the keyboard cursor is (see ChatRow).
  const openChatId = useOpenChatId();
  // The open chat is about to leave the list, and the other pane would go
  // empty. Open the chat that takes its row instead, with the keyboard still
  // here in the list. A pinned chat keeps its row, so it stays open.
  const moveOn = useCallback((c: ChatCard) => {
    if (c.chat_id !== openChatId || c.pinned) return;
    const next = chatBelow(c.chat_id);
    navigate(next ? chatHref(next) : "/chats", { replace: true, state: KEEP_PANE });
  }, [navigate, openChatId]);
  const onArchive = useCallback(
    (c: ChatCard) => {
      // Skip no-ops (so we never fire a request for a chat with nothing to
      // archive): A threaded chat whose threads are all done (n_threads === 0),
      // or an already-done un-threaded chat.
      if (c.threaded ? c.n_threads === 0 : c.archived) return;
      // All, or a draft under Open, keeps the done chat on the list, so it
      // stays open too.
      if (!(filter === "All" || (filter === "Open" && drafts.has(c.chat_id)))) {
        moveOn(c);
      }
      archiveChat.mutate(c.chat_id);
    }, [archiveChat, drafts, filter, moveOn]);
  // Snooze needs no confirm (reversible, time-boxed): A threaded chat snoozes its
  // open threads server-side, an un-threaded chat snoozes the whole chat. It
  // leaves the list under every lens.
  const { snoozeChat } = useSnooze();
  const { togglePin } = usePin();
  const onPin = useCallback(
    (c: ChatCard) => togglePin(c.chat_id, c.pinned), [togglePin]);
  const onSnooze = useCallback((c: ChatCard) => {
    moveOn(c);
    snoozeChat(c.chat_id);
  }, [moveOn, snoozeChat]);
  // For the conversation beside the list, which moves on to the next chat too.
  useEffect(
    () => showChatRows(chats.map((c) => c.chat_id), openChatId),
    [chats, openChatId]);
  const { focusedIndex, focusRow, navProps } = useListNav(chats, toOf, {
    storageKey: "chats",
    // So the cursor stays on the chat a done one hands its row to (see onArchive).
    keyOf: (c) => c.chat_id,
    onArchive,
    onSnooze,
    onPin,
    // `a` steps in and out of All, the one lens that changes what the whole app
    // is showing. New is a chip-only choice: It filters this list alone.
    onToggleArchived: () => setFilter(filter === "All" ? "Open" : "All"),
  });

  // The cursor follows the chat the other pane opens, so ← hands the keyboard
  // back to the chat you were just reading and `e`/`b` act on THAT one. The
  // relationship is one-way: j/k walks the list without opening anything, and
  // must not drag the ring back to the open chat.
  //
  // Only when the open chat CHANGES, which is what a click on a notification
  // does: It switches the conversation from outside this list, and the ring
  // stayed on the chat that was open before (feedback #3, 2026-08-25).
  //
  // A LAYOUT effect, so the cursor is on its row before anything else renders.
  // A plain one could set the index in the same render as the done chat drops
  // out above it, and the cursor landed one row below the chat that opened.
  const openRow = chats.findIndex((c) => c.chat_id === openChatId);
  // Starts as null rather than as the chat already open, so a fresh load of a
  // chat's URL lands the cursor on its row too instead of on the first one.
  const followed = useRef<string | null>(null);
  useLayoutEffect(() => {
    // A chat the current lens hides has no row to move to: leave `followed`
    // alone so it still gets the cursor if the lens later lets it back in.
    if (openChatId === followed.current || openRow < 0) return;
    followed.current = openChatId;
    focusRow(openRow);
  }, [openChatId, openRow, focusRow]);

  return (
    <Stack gap="xs">
      {/* Scrolls away with the list. The chips below it don't. The count is
          WhatsApp's own unread across what is listed: A different number from
          the switcher's badge, which counts CHATS. */}
      <Group gap="sm" align="center">
        <Title order={3}>Chats</Title>
        {nNew > 0 && (
          <Text
            span
            style={{
              background: "var(--ut-soft)", color: "var(--ut-deep)",
              borderRadius: "var(--mantine-radius-sm)",
              fontSize: 11.5, fontWeight: 700, padding: "4px 8px",
            }}
          >
            {nNew} new
          </Text>
        )}
      </Group>

      <Group
        gap={8} wrap="wrap"
        data-nav-inset="top"
        style={{
          background: "var(--ut-panel)", paddingBottom: 8, paddingTop: 2,
          position: "sticky", top: 0, zIndex: 2,
        }}
      >
        {FILTERS.map((f) => (
          <Chip
            key={f}
            label={f}
            count={counts[f]}
            on={filter === f}
            onClick={() => setFilter(f)}
          />
        ))}
      </Group>

      {isLoading ? (
        <Center mih={240}><Loader /></Center>
      ) : chats.length === 0 ? (
        <Text c="dimmed" ta="center" py={48} size="sm">{NOTHING[filter]}</Text>
      ) : (
        <Stack gap={2}>
          {chats.map((c, i) => {
            const section = sectionOf(c, today);
            return (
              <Fragment key={c.chat_id}>
                {(i === 0 || sectionOf(chats[i - 1], today) !== section) && (
                  <SectionHead label={section} row={i} />
                )}
                <SwipeActions
                  enabled={touch}
                  right={doneSwipe(() => onArchive(c))}
                  left={snoozeSwipe(() => onSnooze(c))}
                >
                  <ChatRow
                    c={c}
                    focused={i === focusedIndex}
                    selected={c.chat_id === openChatId}
                    onArchive={() => onArchive(c)}
                    onSnooze={() => onSnooze(c)}
                    onPin={() => onPin(c)}
                    {...navProps(i)}
                  />
                </SwipeActions>
              </Fragment>
            );
          })}
        </Stack>
      )}
    </Stack>
  );
}

function Chip(
  { label, count, on, onClick }:
  { label: string; count: number; on: boolean; onClick: () => void },
) {
  return (
    <UnstyledButton
      onClick={onClick}
      style={{
        alignItems: "center", background: on ? "var(--ut-accent)" : "transparent",
        border: `1px solid ${on ? "transparent" : "var(--ut-line2)"}`,
        borderRadius: "var(--mantine-radius-md)",
        color: on ? "var(--ut-on-accent)" : "var(--ut-muted)", display: "flex",
        fontSize: 12.5, fontWeight: 600, gap: 4, height: 32, padding: "0 12px",
      }}
    >
      {label}
      {count > 0 && <span style={{ fontSize: 11, opacity: 0.65 }}>{count}</span>}
    </UnstyledButton>
  );
}

function ChatRow({
  c, focused, selected, onArchive, onSnooze, onPin, ...rest
}: {
  c: ChatCard; focused: boolean; selected: boolean;
  onArchive?: () => void; onSnooze?: () => void; onPin?: () => void;
}) {
  const T = useText();
  // Ticks once a minute so the age doesn't freeze at whatever it said when the
  // list last rendered: This pane can sit open for hours between refetches.
  const now = useNow();
  const age = c.last_ts ? shortAge(c.last_ts, now) : "·";
  const to = `/chats/${encodeURIComponent(c.chat_id)}`;
  // What still wants you, in the unit this row drills into: Threads for a
  // threaded chat, messages for the rest. A threaded chat spends it on the ↳
  // pill instead of the count pill, so the same number is never printed twice.
  const nOpen = c.threaded ? c.n_threads : c.n_open;
  const open = nOpen > 0;
  const group = c.n_members != null || (c.n_participants ?? 0) > 2;
  // A 1:1 drops the name: The row's title is already that person. "You" is the
  // exception, because the alternative is a line I cannot tell from theirs.
  const who = c.preview_from_me ? "You" : group ? T.name(c.preview_sender) : "";
  const body = T.rich(c.preview);

  return (
    <Link
      to={to}
      className="ut-card ut-row"
      data-focused={focused || undefined}
      style={{
        alignItems: "center", color: "inherit", display: "flex",
        borderRadius: "var(--mantine-radius-md)",
        gap: 12, padding: 12, position: "relative", textDecoration: "none",
        transition: "background 120ms",
        // Two different things, so two different treatments: The RING is the
        // keyboard cursor (and blanks in the resting pane, see nav/Pane), the
        // FILL is the chat open beside the list. They were both the fill until
        // 2026-08-20, which made j/k look like it was opening chats.
        background: selected ? "var(--ut-soft)" : open ? "var(--ut-tint)" : undefined,
        boxShadow: focused ? "inset 0 0 0 2px var(--ut-ring)" : undefined,
      }}
      {...rest}
    >
      <CardActions
        onArchive={onArchive}
        onSnooze={onSnooze}
        onPin={onPin}
        pinned={c.pinned}
        archiveLabel="Mark done (e)"
        // The row's top-right corner belongs to the time, so these sit over the
        // counts instead, on a chip of panel so the text doesn't show through.
        style={{
          background: "var(--ut-panel)", borderRadius: "var(--mantine-radius-sm)",
          padding: 2, right: 8, top: "50%", transform: "translateY(-50%)",
        }}
      />
      <Avatar id={c.chat_id} name={c.name} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <Group gap={8} align="baseline" wrap="nowrap">
          <Text fw={open ? 700 : 600} lineClamp={1} style={{ flex: 1, minWidth: 0 }}>
            {c.name ?? c.chat_id}
          </Text>
          {c.threaded && nOpen > 0 && (
            <Text
              span
              title={`${nOpen} thread${nOpen === 1 ? "" : "s"} awaiting you`}
              style={{
                alignSelf: "center", background: "var(--ut-soft)",
                borderRadius: "var(--mantine-radius-xs)",
                color: "var(--ut-deep)", flex: "none", fontSize: 10.5,
                fontWeight: 700, padding: "1px 8px", whiteSpace: "nowrap",
              }}
            >
              ↳{nOpen}
            </Text>
          )}
          {c.pinned && (
            <IconPinFilled
              size={13} aria-label="Pinned" color="var(--ut-muted)"
              style={{ alignSelf: "center", flex: "none" }}
            />
          )}
          <Text
            size="xs" fw={open ? 700 : 500} title={absDateTime(c.last_ts)}
            c={open ? "brand" : "dimmed"} style={{ flex: "none" }}
          >
            {age}
          </Text>
        </Group>
        <Group gap={8} wrap="nowrap" mt={2}>
          <Text
            fz={13} lineClamp={1} c={open ? undefined : "dimmed"}
            fw={open ? 600 : undefined} style={{ flex: 1, minWidth: 0 }}
          >
            {who && `${who}: `}
            {body || <Text span c="dimmed" fs="italic">media</Text>}
          </Text>
          <CountPill nNew={c.n_unread} nOpen={c.threaded ? 0 : nOpen} />
        </Group>
      </div>
    </Link>
  );
}

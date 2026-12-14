import { useCallback, useState } from "react";
import {
  Stack, Group, Title, Text, Badge, Card, Loader, Center,
  Tooltip, ActionIcon,
} from "@mantine/core";
import {
  IconAlarmSnooze, IconAlarm, IconChevronDown, IconChevronRight,
} from "@tabler/icons-react";
import { useQuery, keepPreviousData } from "@tanstack/react-query";
import { Link } from "react-router-dom";
// SnoozedData is aliased: The page component owns the name `SnoozedPage`.
import {
  api, ChatCard, ThreadCard, type SnoozedPage as SnoozedData,
} from "../api/client";
import { useText } from "../lib/contacts";
import { useListNav } from "../nav/useListNav";
import { fromState } from "../nav/origin";
import { focusRing } from "../nav/focusRing";
import { useSnooze, snoozeUntilLabel } from "../lib/useSnooze";
import { shortAge, absDateTime } from "../lib/dates";

// The Snoozed view: Everything hidden until ~6am (or the next message), whole
// un-threaded chats and individual threads, soonest-to-wake first. `b` (or the
// card's alarm button) unsnoozes the focused item, which reappears in its normal
// list. Each card links back to its conversation.
//
// Threads are grouped by chat, so snoozing a whole chat shows as ONE card rather
// than scattering a card per thread. A group expands in place (Enter / click)
// instead of drilling in: Its threads are hidden from the chat's own list while
// they sleep, and its alarm button wakes the whole chat at once.
type SnoozeItem =
  | { kind: "chat"; key: string; until: number | null; chat: ChatCard }
  | {
      kind: "thread"; key: string; until: number | null; thread: ThreadCard;
      nested?: boolean;  // rendered inside an expanded group
    }
  | {
      kind: "group"; key: string; until: number | null;
      chatId: string; name: string; threads: ThreadCard[];
    };

// Where a row opens: Its thread, or its chat (raw message list when un-threaded).
const hrefOf = (it: Exclude<SnoozeItem, { kind: "group" }>) =>
  it.kind === "thread"
    ? `/threads/${it.thread.thread_id}`
    : `/chats/${encodeURIComponent(it.chat.chat_id)}${
        it.chat.threaded ? "" : "/messages"}`;

// One ordered list (chats + threads, grouped by chat) by wake time, for
// keyboard nav. An expanded group is followed by its own thread rows.
function snoozeItems(
  data: SnoozedData | undefined, expanded: ReadonlySet<string>,
): SnoozeItem[] {
  const threadItem = (t: ThreadCard, nested?: boolean): SnoozeItem => ({
    kind: "thread", key: `t:${t.thread_id}`, until: t.snooze_until, thread: t,
    nested,
  });
  const byChat = new Map<string, ThreadCard[]>();
  for (const t of data?.threads ?? []) {
    const group = byChat.get(t.chat_id);
    if (group) group.push(t);
    else byChat.set(t.chat_id, [t]);
  }
  // Top-level cards, each with the rows it reveals when expanded.
  const cards: { it: SnoozeItem; rows: SnoozeItem[] }[] = [];
  for (const c of data?.chats ?? []) {
    cards.push({
      it: { kind: "chat", key: `c:${c.chat_id}`, until: c.snooze_until, chat: c },
      rows: [],
    });
  }
  for (const [chatId, threads] of byChat) {
    // A lone snoozed thread stays a plain thread card: Grouping one item
    // would only add a click.
    if (threads.length === 1) {
      cards.push({ it: threadItem(threads[0]), rows: [] });
      continue;
    }
    // The group wakes when its earliest thread does.
    const until = Math.min(...threads.map((t) => t.snooze_until ?? Infinity));
    cards.push({
      it: {
        kind: "group", key: `g:${chatId}`, chatId,
        until: Number.isFinite(until) ? until : null,
        name: threads[0].chat_name ?? chatId,
        threads,
      },
      rows: threads.map((t) => threadItem(t, true)),
    });
  }
  cards.sort((a, b) => (a.it.until ?? Infinity) - (b.it.until ?? Infinity));
  return cards.flatMap(({ it, rows }) =>
    expanded.has(it.key) ? [it, ...rows] : [it]);
}

export default function SnoozedPage() {
  const { data, isLoading } = useQuery({
    queryKey: ["snoozed"],
    queryFn: () => api.snoozed(),
    placeholderData: keepPreviousData,
  });
  const { unsnoozeThread, unsnoozeChat } = useSnooze();
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const toggle = (key: string) => setExpanded((prev) => {
    const next = new Set(prev);
    if (!next.delete(key)) next.add(key);
    return next;
  });

  const items = snoozeItems(data, expanded);

  const toOf = (it: SnoozeItem) => {
    if (it.kind === "group") return null;  // expands instead (see onOpen)
    return { to: hrefOf(it), state: fromState("/snoozed") };
  };
  const unsnooze = useCallback((it: SnoozeItem) => {
    if (it.kind === "thread") unsnoozeThread(it.thread.thread_id);
    else unsnoozeChat(it.kind === "chat" ? it.chat.chat_id : it.chatId);
  }, [unsnoozeChat, unsnoozeThread]);
  const { focusedIndex, navProps } = useListNav(items, toOf, {
    storageKey: "snoozed",
    onOpen: (it) => { if (it.kind === "group") toggle(it.key); },
    onSnooze: unsnooze, // in this view `b` unsnoozes the focused item
  });

  // Count cards, not rows, so the header agrees with the switcher's badge.
  const n = items.filter((it) => it.kind !== "thread" || !it.nested).length;

  return (
    <Stack>
      <div>
        <Title order={4}>
          Snoozed
          {data ? <Text span c="dimmed"> · {n}</Text> : null}
        </Title>
        <Text size="sm" c="dimmed">
          Hidden until ~6am (or the next message). Press <b>b</b> (or the alarm
          button) to wake one now: On a chat, that wakes all its threads.
        </Text>
      </div>

      {isLoading ? (
        <Center mih={240}><Loader /></Center>
      ) : items.length === 0 ? (
        <Center mih={200}>
          <Group gap={8} c="dimmed">
            <IconAlarmSnooze size={18} />
            <Text>Nothing snoozed.</Text>
          </Group>
        </Center>
      ) : (
        <Stack gap="sm">
          {items.map((it, i) => (
            it.kind === "group" ? (
              <SnoozeGroupCard
                key={it.key}
                it={it}
                focused={i === focusedIndex}
                expanded={expanded.has(it.key)}
                onToggle={() => toggle(it.key)}
                onUnsnooze={() => unsnooze(it)}
                {...navProps(i)}
              />
            ) : (
              <SnoozeItemCard
                key={it.key}
                it={it}
                focused={i === focusedIndex}
                onUnsnooze={() => unsnooze(it)}
                {...navProps(i)}
              />
            )
          ))}
        </Stack>
      )}
    </Stack>
  );
}

// Shared by both card kinds: Wake this item now.
function UnsnoozeButton({ label, onUnsnooze }: { label: string; onUnsnooze: () => void }) {
  return (
    <Tooltip label={label} openDelay={400}>
      <ActionIcon
        variant="subtle"
        color="brand"
        aria-label={label}
        style={{ position: "absolute", top: 6, right: 6, zIndex: 1 }}
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
          onUnsnooze();
        }}
      >
        <IconAlarm size={18} />
      </ActionIcon>
    </Tooltip>
  );
}

function WakeBadge({ until }: { until: number | null }) {
  return (
    <Badge variant="light" color="grape" leftSection={<IconAlarmSnooze size={12} />}>
      {until ? `wakes ${snoozeUntilLabel(until)}` : "snoozed"}
    </Badge>
  );
}

// One chat's snoozed threads, collapsed into a single card. Not a Link: the
// threads it stands for are hidden from the chat's thread list while snoozed, so
// it expands in place and each row drills in on its own.
function SnoozeGroupCard({
  it, focused, expanded, onToggle, onUnsnooze, onClick, ...rest
}: {
  it: Extract<SnoozeItem, { kind: "group" }>;
  focused: boolean;
  expanded: boolean;
  onToggle: () => void;
  onUnsnooze: () => void;
  onClick?: () => void;  // from navProps: Sync the keyboard cursor to this row
}) {
  const Chevron = expanded ? IconChevronDown : IconChevronRight;
  return (
    <Card
      withBorder
      padding="md"
      radius="md"
      className="ut-card"
      style={{ ...focusRing(focused), cursor: "pointer", position: "relative" }}
      {...rest}
      onClick={() => { onClick?.(); onToggle(); }}
    >
      <UnsnoozeButton label="Wake all (b)" onUnsnooze={onUnsnooze} />
      <Group gap={6} wrap="nowrap" pr={24}>
        <Chevron size={16} />
        <Text fw={600} lineClamp={1}>{it.name}</Text>
      </Group>
      <Group justify="space-between" mt="sm" wrap="nowrap">
        <Group gap="xs" wrap="nowrap">
          <WakeBadge until={it.until} />
          <Badge variant="light" color="gray">{it.threads.length} threads</Badge>
        </Group>
      </Group>
    </Card>
  );
}

function SnoozeItemCard({
  it, focused, onUnsnooze, ...rest
}: {
  it: Exclude<SnoozeItem, { kind: "group" }>;
  focused: boolean;
  onUnsnooze: () => void;
}) {
  const T = useText();

  // Title + a "which conversation" subtitle (dropped inside a group, where the
  // card above already names the chat).
  const title = it.kind === "chat"
    ? (it.chat.name ?? it.chat.chat_id)
    : (it.thread.summary ? T.text(it.thread.summary)
        : it.thread.label ?? (T.body(it.thread.preview) || "media only"));
  const subtitle = it.kind === "thread" && !it.nested
    ? (it.thread.chat_name ?? it.thread.chat_id)
    : null;
  const lastTs = it.kind === "chat" ? it.chat.last_ts : it.thread.end_ts;

  return (
    <Card
      component={Link}
      to={hrefOf(it)}
      state={fromState("/snoozed")}
      withBorder
      padding="md"
      radius="md"
      ml={it.kind === "thread" && it.nested ? "xl" : undefined}
      style={{ ...focusRing(focused), position: "relative" }}
      {...rest}
    >
      <UnsnoozeButton label="Unsnooze now (b)" onUnsnooze={onUnsnooze} />

      <Text fw={600} lineClamp={2} mb={4} pr={24}>{title}</Text>
      {subtitle && (
        <Text size="sm" c="dimmed" lineClamp={1}>{subtitle}</Text>
      )}
      <Group justify="space-between" mt="sm" wrap="nowrap">
        <WakeBadge until={it.until} />
        {lastTs && (
          <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }} title={absDateTime(lastTs)}>
            {shortAge(lastTs)}
          </Text>
        )}
      </Group>
    </Card>
  );
}

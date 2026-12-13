import { Card, Text, Group, Badge } from "@mantine/core";
import { Link } from "react-router-dom";
import { ThreadCard } from "../api/client";
import { useText } from "../lib/contacts";
import { focusRing } from "../nav/focusRing";
import { WaUnreadBadge } from "./WaUnreadBadge";
import { CardActions } from "./CardActions";
import { shortAge, absDateTime } from "../lib/dates";

// One thread card. `showChatName` leads the names line with the chat it came
// from, for a list that spans chats; a single chat's thread list shows just the
// top participants.
export function ThreadCardView({
  t, focused, showChatName, linkState, onArchive, onSnooze, onMute, muteLabel,
  ...rest
}: {
  t: ThreadCard;
  focused: boolean;
  showChatName?: boolean;
  // Marks the drill-down as opened from this list, so Esc/u climb back HERE
  // rather than into the thread's chat. See nav/origin.
  linkState?: unknown;
  onArchive?: () => void;
  onSnooze?: () => void;
  onMute?: () => void;
  muteLabel?: string;
}) {
  const T = useText();
  const names = showChatName
    ? [t.chat_name ?? t.chat_id, ...t.top_senders.map((s) => T.name(s))]
        .filter(Boolean).join(" · ")
    : t.top_senders.map((s) => T.name(s)).join(", ");
  return (
    <Card
      component={Link}
      to={`/threads/${t.thread_id}`}
      state={linkState}
      withBorder
      padding="md"
      radius="md"
      className="ut-card"
      data-focused={focused || undefined}
      style={{ ...focusRing(focused), position: "relative", opacity: t.archived ? 0.55 : 1 }}
      {...rest}
    >
      <CardActions
        onArchive={onArchive}
        onSnooze={onSnooze}
        onMute={onMute}
        muteLabel={muteLabel}
        muted={t.muted}
      />
      {/* Clear the hover actions: ~28px per button that's actually rendered. */}
      <Text
        fw={600}
        lineClamp={2}
        mb={4}
        pr={28 * [onArchive, onSnooze, onMute].filter(Boolean).length}
      >
        {t.summary ? T.text(t.summary)
          : t.label ?? (T.rich(t.preview) || <Text span c="dimmed" fs="italic">media only</Text>)}
      </Text>
      {names && <Text size="sm" c="dimmed" lineClamp={1}>{names}</Text>}
      <Group justify="space-between" mt="sm" wrap="nowrap">
        <Group gap="xs" wrap="nowrap">
          {t.archived && <Badge variant="light" color="gray">archived</Badge>}
          {t.muted && <Badge variant="light" color="grape">muted</Badge>}
          <WaUnreadBadge count={t.n_unread ?? 0} />
          <Badge variant="light" color="gray">{t.n_msgs} msgs</Badge>
          <Badge variant="light" color="gray">{t.n_senders} people</Badge>
        </Group>
        <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }} title={absDateTime(t.end_ts ?? t.start_ts)}>
          {shortAge(t.end_ts ?? t.start_ts)}
        </Text>
      </Group>
    </Card>
  );
}

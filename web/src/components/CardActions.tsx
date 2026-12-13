import { ActionIcon, Group, Tooltip } from "@mantine/core";
import {
  IconAlarmSnooze, IconArchive, IconBell, IconBellOff, IconPencil, IconPin,
  IconPinnedOff, IconTrash,
} from "@tabler/icons-react";

// Per-card action buttons pinned to a card's top-right corner. The wrapper's
// `ut-card-actions` class keeps them invisible until the card is hovered or
// focused, and hides them on touch (swipe gestures cover mobile): See
// styles.css; the card itself needs the `ut-card` class (+ data-focused from
// the keyboard cursor) and `position: relative`. Cards are Links, so a click
// here must NOT follow the link or bubble to the keyboard cursor.
export function CardActions({
  onArchive,
  onSnooze,
  onMute,
  onPin,
  onEdit,
  onDelete,
  always = false,
  archiveLabel = "Archive (e)",
  snoozeLabel = "Snooze until ~6am (b)",
  muteLabel = "Mute this thread (m)",
  // The card is already muted (the Muted view), so the button un-mutes: Plain
  // bell, not a crossed-out one, which would read as "mute" a second time.
  muted = false,
  // The chat is pinned, so the button unpins.
  pinned = false,
  editLabel = "Edit",
  deleteLabel = "Delete",
  style,
}: {
  onArchive?: () => void;
  onSnooze?: () => void;
  onMute?: () => void;
  onPin?: () => void;
  onEdit?: () => void;
  onDelete?: () => void;
  // For cards with no swipe fallback: Hiding these on touch would leave their
  // only actions unreachable on a phone.
  always?: boolean;
  archiveLabel?: string;
  snoozeLabel?: string;
  muteLabel?: string;
  muted?: boolean;
  pinned?: boolean;
  editLabel?: string;
  deleteLabel?: string;
  // Overrides the top-right corner placement, for cards whose corner is spoken
  // for (the chat row keeps its time there).
  style?: React.CSSProperties;
}) {
  const stop = (e: React.MouseEvent, fn: () => void) => {
    e.preventDefault();
    e.stopPropagation();
    fn();
  };
  return (
    <Group
      className={`ut-card-actions${always ? " ut-card-actions--always" : ""}`}
      gap={2}
      wrap="nowrap"
      style={{ position: "absolute", top: 6, right: 6, zIndex: 1, ...style }}
    >
      {onArchive && (
        <Tooltip label={archiveLabel} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="gray"
            aria-label="Archive"
            onClick={(e) => stop(e, onArchive)}
          >
            <IconArchive size={18} />
          </ActionIcon>
        </Tooltip>
      )}
      {onSnooze && (
        <Tooltip label={snoozeLabel} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="gray"
            aria-label="Snooze"
            onClick={(e) => stop(e, onSnooze)}
          >
            <IconAlarmSnooze size={18} />
          </ActionIcon>
        </Tooltip>
      )}
      {onMute && (
        <Tooltip label={muteLabel} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="gray"
            aria-label={muted ? "Unmute" : "Mute"}
            onClick={(e) => stop(e, onMute)}
          >
            {muted ? <IconBell size={18} /> : <IconBellOff size={18} />}
          </ActionIcon>
        </Tooltip>
      )}
      {onPin && (
        <Tooltip label={pinned ? "Unpin (p)" : "Pin to the top (p)"} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="gray"
            aria-label={pinned ? "Unpin" : "Pin"}
            onClick={(e) => stop(e, onPin)}
          >
            {pinned ? <IconPinnedOff size={18} /> : <IconPin size={18} />}
          </ActionIcon>
        </Tooltip>
      )}
      {onEdit && (
        <Tooltip label={editLabel} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="gray"
            aria-label="Edit"
            onClick={(e) => stop(e, onEdit)}
          >
            <IconPencil size={18} />
          </ActionIcon>
        </Tooltip>
      )}
      {/* Red because this one is the only card action that cannot be undone. */}
      {onDelete && (
        <Tooltip label={deleteLabel} openDelay={400}>
          <ActionIcon
            variant="subtle"
            color="red"
            aria-label="Delete"
            onClick={(e) => stop(e, onDelete)}
          >
            <IconTrash size={18} />
          </ActionIcon>
        </Tooltip>
      )}
    </Group>
  );
}

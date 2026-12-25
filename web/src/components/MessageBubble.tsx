import { Anchor, Badge, Group, Text } from "@mantine/core";
import { IconCircleDashed } from "@tabler/icons-react";
import { MessageOut } from "../api/client";
import { useText } from "../lib/contacts";
import { emojiScale } from "../lib/emoji";
import { useLongPress } from "../lib/useLongPress";
import {
  MessageActions, MessageMedia, QuoteBlock, ReactionPill, Ticks, reactionsOf,
} from "./messageParts";
import { senderColor } from "../lib/senderColor";
import { waFormat } from "../lib/waFormat";
import { absDateTime, clockTime } from "../lib/dates";

// Past the 24px WCAG minimum on purpose: Clicking a pill sends a real
// reaction to a real person, so a misclick is not just an undo.
const REACTION_H = 26;

type Props = {
  m: MessageOut;
  focused: boolean;
  // First of a run by the same person: Only then does the bubble get a name and
  // the gap above it. A run reads as one turn in the conversation.
  first: boolean;
  // Names are noise in a 1:1, there are only two people and one of them is you.
  group: boolean;
  saved?: boolean;
  onToggleSave?: (msgId: number) => void;
  onReply?: () => void;
  onReact?: () => void;
  // Rewrite this message, in the composer. Shown only where WhatsApp would still
  // accept the edit: MessageActions gates it on canEdit, so pass it freely.
  onEdit?: () => void;
  // Mark this one message done, or open it again (`m.archived` says which). The
  // only triage handle a message has when its thread is too short to be given a
  // card (see Conversation.MIN_THREAD_CARD).
  onArchive?: () => void;
  // Clicking a reaction pill: Make that emoji my reaction, or take mine off if
  // it already is. Omit it and the pills are inert tallies.
  onReactWith?: () => void;   // clicking a pill: Opens the reaction sheet
  pendingReaction?: string;
  // Touch only: Press and hold to raise everything above as a sheet, since none
  // of the hover buttons exist on a phone. Passed only where the gesture
  // applies, so undefined means desktop.
  onLongPress?: () => void;
  // A send the server never took (status "failed"): Post it again, or drop it.
  onRetry?: () => void;
  onDelete?: () => void;
};

// Under a failed send: What happened, and the two ways on.
function FailedLine({ error, onRetry, onDelete }: {
  error?: string;
  onRetry?: () => void;
  onDelete?: () => void;
}) {
  // stopPropagation: The row's own click moves the list cursor.
  const act = (fn?: () => void) => (e: React.MouseEvent) => {
    e.stopPropagation();
    fn?.();
  };
  return (
    <Group gap={6} wrap="nowrap" mt={4} mx={4}>
      <Text span c="red" fz={12} fw={600}>
        {error ? `Not sent: ${error}` : "Not sent"}
      </Text>
      <Text span c="dimmed" fz={12}>·</Text>
      <Anchor component="button" type="button" fz={12} fw={600} onClick={act(onRetry)}>
        Retry
      </Anchor>
      <Text span c="dimmed" fz={12}>·</Text>
      <Anchor
        component="button" type="button" fz={12} fw={600} c="dimmed"
        onClick={act(onDelete)}
      >
        Delete
      </Anchor>
    </Group>
  );
}

// One message in the conversation feed: a bubble on its sender's side, tinted
// accent for mine. The parts inside it (quote, media, reactions, ticks) are the
// same ones MessageCard frames: See messageParts.
//
// The time lives INSIDE the bubble, bottom-right, rather than on a header row.
// That is what buys the feed its density: A one-word reply is a one-line bubble
// instead of three, and a burst of them reads as the burst it was.
export function MessageBubble({
  m, focused, first, group, saved, onToggleSave, onReply, onReact, onEdit,
  onArchive, onReactWith, pendingReaction, onLongPress, onRetry, onDelete, ...rest
}: Props) {
  const T = useText();
  // `style` separately: this bubble has its own, and a blind spread would drop it.
  const { style: pressStyle, ...press } = useLongPress(onLongPress);
  const caption = T.body(m.body);
  // A body that is nothing but emoji is drawn large (lib/emoji). Not when it
  // captions media, where it is a caption and not the message.
  const bigEmoji = m.is_media ? 1 : emojiScale(caption);
  const hasReply = m.reply_to_id != null || !!m.reply_body;
  const reactions = reactionsOf(m, pendingReaction);
  const mine = m.from_me;
  // Named, not inlined in the style objects: React Compiler skips a component
  // whose computed object key is anything but a plain identifier.
  const tailCorner = mine ? "borderBottomRightRadius" : "borderBottomLeftRadius";
  const outside = mine ? "right" : "left";
  const showName = group && !mine && first;
  const who = T.name(m.sender);

  return (
    <div
      id={`msg-${m.msg_id}`}
      style={{
        display: "flex", flexDirection: "column",
        alignItems: mine ? "flex-end" : "flex-start",
        padding: `${first ? 12 : 4}px 2px 4px`,
        // Only ever set with the archived lens on, where a done message sits
        // among open ones and nothing else says which is which. Faded rather
        // than recoloured: Both bubble colours already mean something.
        opacity: m.archived ? 0.5 : undefined,
        ...pressStyle,
      }}
      {...rest}
      {...press}
    >
      {showName && (
        <Text
          fz={12} fw={700} ml={12} mb={4}
          // Coloured on the RESOLVED name, not the raw sender: A thread card
          // has only names to hash its faces from (top_senders), so hashing the
          // raw id here would give the same person two different colours, and
          // one person reached under two ids (a LID and a phone number) two
          // more. The cost is that renaming a contact recolours them.
          style={{ color: senderColor(who), letterSpacing: "-0.01em" }}
        >
          {who || "Unknown"}
          {m.is_status && (
            <Badge
              size="xs" variant="light" color="grape" ml={6}
              leftSection={<IconCircleDashed size={11} />}
            >
              Status
            </Badge>
          )}
        </Text>
      )}
      <div
        style={{
          position: "relative",
          maxWidth: "min(var(--ut-bubble-cap), var(--ut-bubble-max))", minWidth: 0,
          padding: "8px 12px 4px",
          borderRadius: "var(--mantine-radius-lg)",
          // The tail corner is square, not merely tighter: At 6px it read as a
          // rounded rectangle that had been nudged, and the point is the one
          // thing in the bubble that says which side of the conversation it is on.
          [tailCorner]: 0,
          background: mine ? "var(--ut-bubble-me)" : "var(--ut-them)",
          color: mine ? "var(--ut-on-accent)" : "var(--ut-ink)",
          boxShadow: "var(--ut-shadow-s)",
          // nav/focusRing's ring, restruck for this ground: my own bubble is the
          // accent, so a full-accent ring flush against the fill would merge into
          // it. The lighter mix plus a wider offset keeps it an edge.
          outline: focused ? "2.5px solid var(--ut-ring-soft)" : undefined,
          outlineOffset: 3,
          // A status update keeps the dashed edge it has everywhere else.
          borderLeft: m.is_status
            ? "3px dashed var(--mantine-color-grape-4)" : undefined,
        }}
      >
        {hasReply && (
          <QuoteBlock m={m} tint={mine ? "var(--ut-on-accent-soft)" : undefined} />
        )}
        <MessageMedia m={m} />
        {caption && (
          <Text
            component="div" mt={m.is_media ? 6 : 0}
            fz={`calc(var(--ut-msg-fz) * ${bigEmoji})`}
            style={{
              lineHeight: bigEmoji > 1 ? 1.15 : 1.45,
              overflowWrap: "anywhere", whiteSpace: "pre-wrap",
            }}
          >
            {waFormat(caption)}
          </Text>
        )}
        <Group gap={4} justify="flex-end" wrap="nowrap" mt={2}
          style={{ fontSize: 10.5, fontWeight: 500 }}
        >
          {/* The fade is on the time alone, not on the row: Opacity multiplies
              down, so a row-level one would take the read ticks' blue with it. */}
          <span title={absDateTime(m.ts)} style={{ opacity: mine ? 0.72 : 0.5 }}>
            {clockTime(m.ts)}
          </span>
          <Ticks m={m} on="bubble" />
        </Group>

        {/* Hover-only, and OUTSIDE the bubble on its open side, so they never sit
            on top of the text the way the card's corner buttons can. */}
        <MessageActions
          m={m}
          saved={saved}
          compact
          onReply={onReply}
          onReact={onReact}
          onEdit={onEdit}
          onToggleSave={onToggleSave}
          onArchive={onArchive}
          className="ut-bubble-actions"
          gap={2}
          style={{
            position: "absolute", top: "50%", transform: "translateY(-50%)",
            [outside]: "calc(100% + 4px)",
          }}
        />
      </div>

      {reactions.length > 0 && (
        // Tucked under the bubble's corner and overlapping it, so they read as
        // applied to the message rather than as a row of their own.
        <Group gap={4} wrap="nowrap" mt={-8} mx={8} style={{ zIndex: 1 }}>
          {reactions.map((r) => (
            <ReactionPill
              key={r.emoji} r={r} h={REACTION_H}
              // Opens the sheet, so it is not gated on `reactable`: A message
              // I can't react to can still show who reacted to it.
              onClick={onReactWith}
              opens
            />
          ))}
        </Group>
      )}
      {m.status === "failed" && (
        <FailedLine error={m.send_error} onRetry={onRetry} onDelete={onDelete} />
      )}
    </div>
  );
}

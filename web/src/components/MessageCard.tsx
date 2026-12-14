import { Group, Text, Card, Badge } from "@mantine/core";
import { IconCircleDashed } from "@tabler/icons-react";
import { MessageOut } from "../api/client";
import { useText } from "../lib/contacts";
import { emojiScale } from "../lib/emoji";
import {
  MessageActions, MessageMedia, QuoteBlock, ReactionPill, Ticks, reactionsOf,
} from "./messageParts";
import { senderColor } from "../lib/senderColor";
import { waFormat } from "../lib/waFormat";
import { relDate, absDateTime } from "../lib/dates";
import { focusRing } from "../nav/focusRing";

// Reaction pills straddle the card's bottom border, so their geometry is shared
// between the pill itself, the card that has to make room below it, and the
// action buttons that share the bottom-right corner on my own messages.
const REACTION_H = 26;
const REACTION_OVERHANG = REACTION_H / 2;
const ACTIONS_BOTTOM = 6;
const ACTIONS_H = 34;

// One message as a standalone CARD: Sender + time, any media, then the
// text/caption and a save/bookmark button in the corner. Used where messages
// arrive out of context and each has to say which conversation it came from,
// the thread view, Saved, and interest hits. The chat feed frames the same parts
// as bubbles instead (MessageBubble). `saved` + `onToggleSave` are optional,
// omit them (Saved does) to hide the button.
export function MessageCard({
  m, focused, saved, onToggleSave, onReply, onReact, onReactWith,
  pendingReaction, ...rest
}: {
  m: MessageOut;
  focused: boolean;
  saved?: boolean;
  onToggleSave?: (msgId: number) => void;
  onReply?: () => void;   // r: Reply to this message (falls back to a quote if
                          // it has no recovered stanza id)
  onReact?: () => void;   // q: Open the reaction picker for this message
  onReactWith?: () => void;   // clicking a pill: Opens the reaction sheet
  pendingReaction?: string; // the reaction I just sent, not yet echoed back
}) {
  const T = useText();
  const when = relDate(m.ts);
  const caption = T.body(m.body);
  // Emoji-only bodies are drawn large here too, so a message reads the same in
  // the card frame as in the bubble (lib/emoji).
  const bigEmoji = m.is_media ? 1 : emojiScale(caption);
  const hasReply = m.reply_to_id != null || !!m.reply_body;
  const reactions = reactionsOf(m, pendingReaction);
  const hasReactions = reactions.length > 0;
  // My own reactions sit in the same bottom-right corner as the action buttons.
  // Lift the buttons clear of the pills rather than letting them graze.
  const actionsBottom =
    hasReactions && m.from_me ? ACTIONS_BOTTOM + REACTION_OVERHANG : ACTIONS_BOTTOM;

  return (
    <Card
      id={`msg-${m.msg_id}`}
      withBorder
      padding="sm"
      radius="md"
      // Extra right padding on the bottom row so the corner Save button never
      // overlaps the caption text.
      style={{
        ...focusRing(focused), position: "relative",
        paddingBottom: onToggleSave ? actionsBottom + ACTIONS_H - ACTIONS_BOTTOM : undefined,
        // The reaction pills hang past the bottom border: Let them out of the
        // card, and take back the space they occupy from the list's gap so the
        // next card doesn't sit under them.
        overflow: hasReactions ? "visible" : undefined,
        marginBottom: hasReactions ? REACTION_OVERHANG : undefined,
        // My own messages get a WhatsApp-style tint so they stand out when
        // scanning a conversation (brand-light adapts to the color scheme).
        background: m.from_me ? "var(--mantine-color-brand-light)" : undefined,
        // A status update is set apart with a dashed accent on the left edge.
        borderLeft: m.is_status ? "3px dashed var(--mantine-color-grape-4)" : undefined,
      }}
      {...rest}
    >
      <Group justify="space-between" mb={4} wrap="nowrap">
        <Group gap={6} wrap="nowrap">
          {/* On the resolved name, like the bubble: See MessageBubble. */}
          <Text fw={600} size="sm" c={m.from_me ? undefined : senderColor(T.name(m.sender))}>
            {m.from_me ? "You" : T.name(m.sender) || "Unknown"}
          </Text>
          {m.is_status && (
            <Badge
              size="xs"
              variant="light"
              color="grape"
              leftSection={<IconCircleDashed size={11} />}
            >
              Status
            </Badge>
          )}
        </Group>
        <Group gap={4} wrap="nowrap">
          <Text size="xs" c="dimmed" title={absDateTime(m.ts)}>{when}</Text>
          <Ticks m={m} />
        </Group>
      </Group>

      {hasReply && <QuoteBlock m={m} />}

      <MessageMedia m={m} caption={caption} />

      {caption && (
        <Text
          component="div" mt={m.is_media ? 6 : 0}
          fz={`calc(var(--ut-msg-fz) * ${bigEmoji})`}
          style={{ lineHeight: bigEmoji > 1 ? 1.15 : undefined, whiteSpace: "pre-wrap" }}
        >
          {waFormat(caption)}
        </Text>
      )}

      {/* Emoji reactions: Pills stuck to the card's bottom edge, half outside it,
          they belong to the message but aren't part of its text. Own side (right)
          for my messages, the sender's side (left) for theirs. Needs the card's
          overflow:visible and a matching marginBottom (see the Card style) to
          clear the next card in the list. */}
      {hasReactions && (
        <Group
          gap={4}
          wrap="nowrap"
          style={{
            position: "absolute", bottom: -REACTION_OVERHANG, zIndex: 1,
            ...(m.from_me ? { right: 16 } : { left: 16 }),
          }}
        >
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

      <MessageActions
        m={m}
        saved={saved}
        onReply={onReply}
        onReact={onReact}
        onToggleSave={onToggleSave}
        gap={2}
        style={{ position: "absolute", bottom: actionsBottom, right: 6 }}
      />
    </Card>
  );
}

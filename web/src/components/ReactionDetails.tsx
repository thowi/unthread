import { Group, Modal, Stack, Text } from "@mantine/core";
import { MessageOut } from "../api/client";
import { useText } from "../lib/contacts";
import { Avatar } from "./Avatar";
import { ReactionRow } from "./Composer";
import { Reaction, ReactionPill, reactionsOf } from "./messageParts";

// The pill row's own height inside the sheet. Taller than the one tucked under a
// bubble, because here the pills are the control rather than a tally.
const PILL_H = 30;

// One reactor, flattened out of the pills: Their name, and what they put on the
// message. `key` has to survive two people reacting with the same emoji and the
// same missing id, which is exactly what a backup-imported group reaction is.
type Row = {
  // What the avatar colour is derived from: The person, so the same face keeps
  // the same circle under two different emoji.
  color: string;
  key: string; name: string; emoji: string; me: boolean;
};

/** Everything about the reactions on one message: What is on it, who put it
 *  there, and how to change my own.
 *
 *  A click on a pill used to toggle straight away. In a group that answers the
 *  wrong question: The tally says three hearts and never says whose (feedback
 *  #5, 2026-08-28). So the click opens this instead, and toggling is the first
 *  thing in it.
 *
 *  Half the archive's reactions name nobody. They came off a phone backup, which
 *  records the reaction's key id where the reactor belongs
 *  (repair_stanza_ids.import_reactions), so those rows read "Someone" rather
 *  than being dropped: The message really does carry that reaction. */
function ReactionDetails({ reactions, canReact, onToggle, onPick }: {
  reactions: Reaction[];
  // Whether I can put anything of my own on this message. False without a
  // recovered stanza id, which is what a reaction has to be addressed to.
  canReact: boolean;
  // Clicking a pill: The emoji I already hold comes off, any other replaces it.
  onToggle: (emoji: string) => void;
  // Picking from the row below: Straight to that emoji, no toggle.
  onPick: (emoji: string) => void;
}) {
  const T = useText();
  const rows: Row[] = [];
  for (const r of reactions) {
    // Me first inside a pill, so the reaction I can take off is the one my eye
    // lands on.
    const actors = [...r.actors].sort((a, b) => Number(b.me) - Number(a.me));
    actors.forEach((a, i) => {
      const name = a.me ? "You" : T.name(a.id) || "Someone";
      rows.push({
        color: a.id ?? name,
        key: `${r.emoji}:${a.id ?? "?"}:${i}`,
        name, emoji: r.emoji, me: a.me,
      });
    });
  }
  return (
    <Stack gap="sm">
      {reactions.length > 0 && (
        <Group gap={6} wrap="wrap">
          {reactions.map((r) => (
            <ReactionPill
              key={r.emoji} r={r} h={PILL_H}
              onClick={canReact ? onToggle : undefined}
            />
          ))}
        </Group>
      )}
      {canReact ? <ReactionRow onPick={onPick} /> : (
        <Text size="sm" c="dimmed">
          Can’t react to this message: WhatsApp’s own id for it was never
          recovered, so there is nothing to address a reaction to.
        </Text>
      )}
      {rows.length > 0 && (
        <Stack gap={2}>
          {rows.map((row) => (
            <Group key={row.key} gap="sm" wrap="nowrap" py={4}>
              <Avatar id={row.color} name={row.name} size={30} />
              <Text size="sm" flex={1} lineClamp={1} fw={row.me ? 600 : 400}>
                {row.name}
              </Text>
              <span style={{ fontSize: 18, lineHeight: 1 }}>{row.emoji}</span>
            </Group>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

/** The sheet as a modal, which is how both message views open it: A click on a
 *  pill, the per-message react button, and the `q` shortcut all land here. */
export function ReactionModal({ target, pending, onClose, onToggle, onPick }: {
  // The message whose reactions are on show, or null while the sheet is shut.
  target: MessageOut | null;
  pending?: string;          // my reaction still in flight (useSend)
  onClose: () => void;
  onToggle: (m: MessageOut, emoji: string) => void;
  onPick: (m: MessageOut, emoji: string) => void;
}) {
  const reactions = target ? reactionsOf(target, pending) : [];
  return (
    <Modal
      opened={!!target}
      onClose={onClose}
      title={reactions.length ? "Reactions" : "React"}
      size="auto"
      centered
    >
      {target && (
        <ReactionDetails
          reactions={reactions}
          canReact={target.reactable}
          onToggle={(emoji) => { onToggle(target, emoji); onClose(); }}
          onPick={(emoji) => { onPick(target, emoji); onClose(); }}
        />
      )}
    </Modal>
  );
}

import { Modal, SimpleGrid, Table, Kbd, Text } from "@mantine/core";

const ROWS: [string, string][] = [
  ["1", "Go to Chats"],
  ["2", "Go to Interests"],
  ["3", "Go to Saved"],
  ["4", "Go to Snoozed"],
  ["j", "Move focus down (a chat: over its messages and thread cards alike)"],
  ["k", "Move focus up"],
  ["← / →", "Out / in one level: the list · a chat · one of its threads"],
  ["G", "Jump to the newest message / the last row"],
  ["Enter", "In one level, the same as → (a message: its photo/video)"],
  ["t", "Open the focused row's thread"],
  ["⌘ Enter", "Composer: send, then mark done"],
  ["c", "Copy the focused message"],
  ["s", "Save / un-save the focused message"],
  ["e", "Mark the focused row done"],
  ["b", "Snooze until ~6am (unsnooze in the Snoozed view)"],
  ["m", "Mute the focused thread for good (unmute in the Muted view)"],
  ["p", "Pin or unpin the chat, here and on WhatsApp"],
  ["f", "Thread view: report this thread as badly cut"],
  ["z", "Undo the last done / snooze / mute"],
  ["a", "Message view: reply to the chat · Lists: Open ⇄ All"],
  ["o", "Open only ⇄ All, anywhere (what `a` does on a list)"],
  ["r", "Reply to the focused message"],
  ["i", "Edit the focused message (mine, text, within 15 min)"],
  ["q", "React to the focused message"],
  ["d", "Light ⇄ dark"],
  ["Esc / u", "Out one level, the same as ← (stops at the top)"],
  ["/", "Focus the search box"],
  ["↓", "From the search box: into the results"],
  ["swipe →", "On touch: swipe a row right to mark it done (the same as e)"],
  ["swipe ←", "On touch: snooze a chat or thread · reply to a message"],
  ["hold", "On touch: press and hold a row for the rest of its actions"],
  ["?", "Show / hide this help"],
];

// Split into `n` columns read DOWN each one, so the order above survives: a
// row-major fill would put shortcut 2 beside shortcut 1 and scatter the groups.
function columns<T>(rows: T[], n: number): T[][] {
  const per = Math.ceil(rows.length / n);
  return Array.from({ length: n }, (_, i) => rows.slice(i * per, (i + 1) * per));
}

// Two side-by-side tables rather than one CSS-multicolumn block: The key column
// only lines up within a <table>, and a ragged left edge is exactly what makes a
// shortcut list hard to skim.
export function ShortcutsHelp({
  opened,
  onClose,
}: {
  opened: boolean;
  onClose: () => void;
}) {
  return (
    <Modal opened={opened} onClose={onClose} title="Keyboard shortcuts" size="xl" centered>
      <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="xl" verticalSpacing={0}>
        {columns(ROWS, 2).map((col, i) => (
          <Table key={i} verticalSpacing={5} withRowBorders={false}>
            <Table.Tbody>
              {col.map(([key, desc]) => (
                <Table.Tr key={key}>
                  <Table.Td style={{ width: 88, verticalAlign: "top" }}>
                    <Kbd>{key}</Kbd>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">{desc}</Text>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        ))}
      </SimpleGrid>
    </Modal>
  );
}

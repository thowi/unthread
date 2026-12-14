import { Button, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";

// The single most-recent undoable triage action (archive / snooze). Both the
// "Undo" button in the confirmation toast and the global `z` shortcut reverse it.
// A module-level singleton on purpose: there's only ever one "last action", and
// it must be reachable from the global key handler (nav/KeyNav) and every page
// without threading state through props or context.
type UndoRun = () => void;
let lastAction: UndoRun | null = null;

// How long the toast stays up. `z` is armed for exactly that long and no longer:
// once the toast is gone, nothing on screen says what `z` would reverse, and a
// stray keypress that quietly re-opens an archive from minutes ago reads as the
// app having lost it. On a Swiss keyboard `z` sits between `t` and `u`, the two
// keys triage leans on, so the stray press is not hypothetical (2026-08-26).
const UNDO_MS = 6000;

function notifyUndone() {
  notifications.show({ message: "Undone", autoClose: 1500 });
}

// Show a confirmation toast for a triage action, with an Undo button, and record
// the action so the `z` key can undo it too. `undo` should perform the reversal
// AND refresh the affected lists (the caller closes over its queryClient). The
// toast's own button always reverses THIS action; `z` reverses whichever action
// was most recent, while its toast is still showing.
export function showUndoable(message: string, undo: UndoRun): void {
  lastAction = undo;
  const id = `undo-${Date.now()}`;
  // Only ever disarm OUR action: By the time the toast closes, a later archive
  // may already have taken the slot, and that one is still undoable.
  const forget = () => {
    if (lastAction === undo) lastAction = null;
  };
  // A timer of our own, NOT the toast's onClose: Mantine (7.17) never calls
  // onClose when a notification auto-closes, so hanging the disarm off it left
  // `z` armed for good: The very bug this is here to fix. Closing the toast by
  // hand therefore leaves `z` live for the rest of the window, which is bounded
  // and harmless: You have just read what it would reverse.
  window.setTimeout(forget, UNDO_MS);
  const run = () => {
    notifications.hide(id);
    forget();
    undo();
    notifyUndone();
  };
  notifications.show({
    id,
    autoClose: UNDO_MS,
    withCloseButton: true,
    message: (
      <Group justify="space-between" wrap="nowrap" gap="sm">
        <Text size="sm">{message}</Text>
        <Button size="compact-xs" variant="white" color="brand" onClick={run}>
          Undo
        </Button>
      </Group>
    ),
  });
}

// Reverse the most recent undoable action, if any. Wired to the `z` key.
export function undoLast(): void {
  const undo = lastAction;
  if (!undo) return;
  lastAction = null;
  undo();
  notifyUndone();
}

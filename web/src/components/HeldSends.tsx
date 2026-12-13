import { Button, Group, Modal, Paper, Stack, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { api, HeldSend } from "../api/client";
import { useText } from "../lib/contacts";
import { absDateTime } from "../lib/dates";
import { useBridgeStatus } from "../lib/useBridgeStatus";

// A send turns held 3 minutes after it was due, with no event to push it.
const REFRESH_MS = 30_000;

const KIND_LABEL: Partial<Record<HeldSend["kind"], string>> = {
  edit: "Edit",
  image: "Photo",
  react: "Reaction",
};

/** Asks about each send that could not go out within 3 minutes, so nothing
 *  goes out long after it made sense (2026-11-18: Day-old replies were queued).
 *  Waits while WhatsApp is offline, since a send would only be held again. */
export function HeldSends() {
  const T = useText();
  const qc = useQueryClient();
  const { reason: offline } = useBridgeStatus();
  const { data } = useQuery({
    queryKey: ["held-sends"],
    queryFn: api.heldSends,
    refetchInterval: REFRESH_MS,
  });
  const decide = useMutation({
    mutationFn: async ({ id, send }: { id: string; send: boolean }) => {
      await (send ? api.sendHeld(id) : api.cancelHeld(id));
    },
    onError: (e) => notifications.show({ color: "red", message: `Couldn't do that: ${e}` }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["held-sends"] }),
  });
  const sends = (data?.sends ?? []).filter(
    (s) => !(decide.isPending && decide.variables.id === s.action_id));
  return (
    <Modal
      opened={!offline && sends.length > 0}
      onClose={() => {}}
      withCloseButton={false}
      closeOnClickOutside={false}
      closeOnEscape={false}
      centered
      title="Send these late messages?"
    >
      <Stack gap="sm">
        <Text size="sm" c="dimmed">
          These could not go out in time. Send each one now, or cancel it.
        </Text>
        {sends.map((s) => (
          <Paper key={s.action_id} withBorder p="sm" radius="md">
            <Text size="xs" c="dimmed">
              {s.chat_name ?? s.chat_id} · {absDateTime(s.due_at)}
              {KIND_LABEL[s.kind] && ` · ${KIND_LABEL[s.kind]}`}
            </Text>
            <Text size="sm" lineClamp={4} style={{ whiteSpace: "pre-wrap" }}>
              {T.body(s.body)}
            </Text>
            <Group justify="flex-end" gap="xs" mt="xs">
              <Button size="xs" variant="default"
                onClick={() => decide.mutate({ id: s.action_id, send: false })}>
                Cancel
              </Button>
              <Button size="xs"
                onClick={() => decide.mutate({ id: s.action_id, send: true })}>
                Send now
              </Button>
            </Group>
          </Paper>
        ))}
      </Stack>
    </Modal>
  );
}

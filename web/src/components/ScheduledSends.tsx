import { ActionIcon, Group, Stack, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { IconClock, IconX } from "@tabler/icons-react";
import { api } from "../api/client";
import { useText } from "../lib/contacts";
import { absDateTime } from "../lib/dates";

// How often to re-read while something waits, so a row moves on (scheduled,
// then sending, then gone) without a reload. The SSE bump only fires when the
// sent message lands, not when its time comes.
const REFRESH_MS = 30_000;

// The chat's messages waiting for their time, above the composer. Each can be
// cancelled until shortly before it goes out. A missed one (the bridge was down
// too long) stays until dismissed, so it can't vanish unseen.
export function ScheduledSends({ chatId }: { chatId: string }) {
  const T = useText();
  const qc = useQueryClient();
  const { data } = useQuery({
    queryKey: ["scheduled", chatId],
    queryFn: () => api.scheduled(chatId),
    refetchInterval: (q) => (q.state.data?.sends.length ? REFRESH_MS : false),
  });
  const cancel = useMutation({
    mutationFn: (actionId: string) => api.cancelScheduled(chatId, actionId),
    onError: (e) => notifications.show({ color: "red", message: `Couldn't cancel: ${e}` }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["scheduled", chatId] }),
  });
  // The one being cancelled leaves at once, rather than after the round-trip.
  const sends = (data?.sends ?? []).filter(
    (s) => !(cancel.isPending && cancel.variables === s.action_id));
  if (!sends.length) return null;
  return (
    <Stack gap={4} mb={8}>
      {sends.map((s) => (
        <Group key={s.action_id} gap="xs" wrap="nowrap">
          <IconClock size={14} color="var(--ut-muted)" style={{ flex: "none" }} />
          <Text
            size="xs" fw={600} c={s.state === "missed" ? "red" : "dimmed"}
            style={{ flex: "none" }}
          >
            {s.state === "sending" ? "Sending…"
              : s.state === "missed" ? `Missed · ${absDateTime(s.send_at)}`
              : absDateTime(s.send_at)}
          </Text>
          <Text size="xs" lineClamp={1} style={{ flex: 1, minWidth: 0 }}>
            {T.rich(s.body)}
          </Text>
          {s.state !== "sending" && (
            <ActionIcon
              variant="subtle" color="gray" size="sm"
              aria-label={s.state === "missed" ? "Dismiss" : "Cancel scheduled message"}
              onClick={() => cancel.mutate(s.action_id)}
            >
              <IconX size={14} />
            </ActionIcon>
          )}
        </Group>
      ))}
    </Stack>
  );
}

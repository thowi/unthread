import { useState } from "react";
import { Button, Overlay, Paper, Stack, Text, Title } from "@mantine/core";
import { absDateTime } from "../lib/dates";
import { useBridgeStatus } from "../lib/useBridgeStatus";

const BODY = {
  bridge: "The connection to WhatsApp stopped",
  whatsapp: "WhatsApp disconnected",
} as const;

/** Covers the app while no new WhatsApp messages can arrive, so stale data is
 *  never mistaken for a quiet day (2026-11-16: A day passed unnoticed). "Keep
 *  reading" hides it until the next outage. */
export function OfflineOverlay() {
  const { reason, since } = useBridgeStatus();
  const outage = reason && `${reason}:${since}`;
  const [dismissed, setDismissed] = useState<string | null>(null);
  if (!outage || outage === dismissed) return null;
  return (
    <Overlay fixed center blur={2} zIndex={300}>
      <Paper p="lg" radius="md" shadow="md" maw={420} mx="md">
        <Stack gap="sm">
          <Title order={4}>
            {reason === "server" ? "Can't reach Unthread" : "No new WhatsApp messages"}
          </Title>
          <Text size="sm">
            {reason === "server"
              ? "Check your internet connection. The app keeps retrying."
              : `${BODY[reason]}${since ? ` on ${absDateTime(since)}` : ""}. `
                + "New messages don't arrive. What you send waits, and if it "
                + "waits more than 3 minutes, you choose whether it still goes out."}
          </Text>
          <Button variant="light" onClick={() => setDismissed(outage)}>
            Keep reading
          </Button>
        </Stack>
      </Paper>
    </Overlay>
  );
}

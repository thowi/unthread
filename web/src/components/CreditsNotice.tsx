import { useState } from "react";
import { Affix, Alert, Anchor, Paper, Stack } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { AiOutage, api } from "../api/client";
import { absDateTime } from "../lib/dates";

const ACCOUNTS: Record<AiOutage["provider"], { name: string; url: string }> = {
  anthropic: { name: "Anthropic", url: "https://platform.claude.com/settings/billing" },
  gemini: { name: "Google", url: "https://aistudio.google.com/projects" },
  openai: {
    name: "OpenAI",
    url: "https://platform.openai.com/settings/organization/billing/overview",
  },
};

const keyOf = (o: AiOutage) => `${o.provider}:${o.since}`;

/** Says which AI features stopped because an AI account ran out of credits
 *  (2026-11-18: New threads went without summaries for hours, unexplained).
 *  Shares useBridgeStatus's query, so it adds no request. */
export function CreditsNotice() {
  const { data } = useQuery({
    queryKey: ["bridge-status"], queryFn: api.bridgeStatus, retry: false,
  });
  const [dismissed, setDismissed] = useState<string[]>([]);
  const outages = (data?.ai_outages ?? []).filter((o) => !dismissed.includes(keyOf(o)));
  if (!outages.length) return null;
  return (
    <Affix position={{ bottom: 16, left: 16 }} maw="calc(100vw - 32px)" w={380}>
      <Stack gap="xs">
        {outages.map((o) => (
          // Paper: The alert's own background is see-through in dark mode.
          <Paper key={keyOf(o)} shadow="md">
            <Alert color="orange" title="AI features paused"
              withCloseButton closeButtonLabel="Dismiss"
              onClose={() => setDismissed((d) => [...d, keyOf(o)])}>
              {`The ${ACCOUNTS[o.provider].name} account ran out of credits on `
                + `${absDateTime(o.since)}. Paused until you top it up: `
                + `${o.features.join(", ")}. `}
              <Anchor href={ACCOUNTS[o.provider].url} target="_blank" rel="noreferrer"
                size="sm">
                Add credits
              </Anchor>
            </Alert>
          </Paper>
        ))}
      </Stack>
    </Affix>
  );
}

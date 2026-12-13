import { useState } from "react";
import { Affix, Alert } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { absDateTime } from "../lib/dates";

/** Says when summaries stop because the AI account ran out of credits
 *  (2026-11-18: New threads went without summaries for hours, unexplained).
 *  Shares useBridgeStatus's query, so it adds no request. */
export function CreditsNotice() {
  const { data } = useQuery({
    queryKey: ["bridge-status"], queryFn: api.bridgeStatus, retry: false,
  });
  const since = data?.llm_out_of_credits_since ?? null;
  const [dismissed, setDismissed] = useState<number | null>(null);
  if (since === null || since === dismissed) return null;
  return (
    <Affix position={{ bottom: 16, left: 16 }} maw="calc(100vw - 32px)" w={380}>
      <Alert color="orange" title="Summaries paused" withCloseButton
        onClose={() => setDismissed(since)}>
        {`The AI account ran out of credits on ${absDateTime(since)}. `
          + "New threads get no summary until it is topped up."}
      </Alert>
    </Affix>
  );
}

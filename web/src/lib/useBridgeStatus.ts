import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";

// The server notices a silent bridge within 30s, so this adds at most 15s.
const POLL_MS = 15_000;

/** Why WhatsApp messages can't flow right now, or null while they can (and
 *  before the first answer). "server" means the app can't reach its own server.
 *  `since` is the last sign of life, unix seconds. Both are primitives, so a
 *  consumer can use them as dependencies directly. */
export function useBridgeStatus() {
  const { data, isError } = useQuery({
    queryKey: ["bridge-status"], queryFn: api.bridgeStatus,
    refetchInterval: POLL_MS, retry: false,
  });
  if (isError) return { reason: "server" as const, since: null };
  if (!data || data.ok) return { reason: null, since: null };
  return { reason: data.reason ?? "bridge", since: data.since };
}

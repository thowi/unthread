import { Button } from "@mantine/core";
import type { ReactNode } from "react";

// One of the pills floating over a message feed: The landmarks behind you, the
// start of the conversation, and the present ahead. Their row is
// pointer-events:none so it doesn't swallow clicks meant for the messages under
// it, which is why each pill takes them back.
export function FeedPill({ icon, loading, onClick, children }: {
  icon: ReactNode;
  // The conversation's "Oldest" has to page the rest of the history in before it
  // can land, which is a wait long enough to look like nothing happened.
  loading?: boolean;
  onClick: () => void;
  children: string;
}) {
  return (
    <Button
      size="compact-sm" radius="xl" variant="default"
      leftSection={icon}
      loading={loading}
      onClick={onClick}
      style={{ boxShadow: "var(--ut-shadow-m)", pointerEvents: "auto" }}
    >
      {children}
    </Button>
  );
}

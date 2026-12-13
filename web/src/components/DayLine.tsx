import { Center, Text } from "@mantine/core";

// The date a run of messages happened on, centred in the feed. Both message
// surfaces use it: A thread can span days just as a chat can, and the bubble
// only carries a clock time.
export function DayLine({ label }: { label: string }) {
  return (
    <Center my={12}>
      <Text
        span
        style={{
          background: "var(--ut-chip)", color: "var(--ut-muted)",
          borderRadius: "var(--mantine-radius-xl)",
          fontSize: 11.5, fontWeight: 600, padding: "4px 12px",
        }}
      >
        {label}
      </Text>
    </Center>
  );
}

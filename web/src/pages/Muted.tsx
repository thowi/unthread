import { Stack, Group, Title, Text, Loader, Center } from "@mantine/core";
import { IconBellOff } from "@tabler/icons-react";
import { useQuery, keepPreviousData } from "@tanstack/react-query";
import { api, ThreadCard } from "../api/client";
import { useListNav } from "../nav/useListNav";
import { ThreadCardView } from "../components/ThreadCardView";
import { useMute } from "../lib/useMute";
import { fromState } from "../nav/origin";

// The Muted view: threads hidden for good, most-recently-muted first. `m` (or
// the card's bell button) unmutes the focused one, which returns to its chat's
// thread list under whatever archive/snooze state it already had.
//
// Reached from the overflow menu rather than the view switcher: Muting is rare
// and the list is meant to be consulted, not worked. Flat, not grouped by chat
// the way Snoozed is: Mutes accumulate one thread at a time over months, so
// there is no burst of same-chat rows to collapse.
export default function MutedPage() {
  const { data, isLoading } = useQuery({
    queryKey: ["muted"],
    queryFn: () => api.muted(),
    placeholderData: keepPreviousData,
  });
  const { unmuteThread } = useMute();
  const threads = data?.threads ?? [];

  const toOf = (t: ThreadCard) =>
    ({ to: `/threads/${t.thread_id}`, state: fromState("/muted") });
  const { focusedIndex, navProps } = useListNav(threads, toOf, {
    storageKey: "muted",
    onMute: (t: ThreadCard) => unmuteThread(t.thread_id),  // `m` unmutes here
  });

  return (
    <Stack>
      <div>
        <Title order={4}>
          Muted
          {data ? <Text span c="dimmed"> · {data.total}</Text> : null}
        </Title>
        <Text size="sm" c="dimmed">
          Hidden from every list, however many messages arrive. Press <b>m</b>{" "}
          (or the bell button) to unmute one.
        </Text>
      </div>

      {isLoading ? (
        <Center mih={240}><Loader /></Center>
      ) : threads.length === 0 ? (
        <Center mih={200}>
          <Group gap={8} c="dimmed">
            <IconBellOff size={18} />
            <Text>Nothing muted.</Text>
          </Group>
        </Center>
      ) : (
        <Stack gap="sm">
          {threads.map((t, i) => (
            <ThreadCardView
              key={t.thread_id}
              t={t}
              focused={i === focusedIndex}
              showChatName
              linkState={fromState("/muted")}
              onMute={() => unmuteThread(t.thread_id)}
              muteLabel="Unmute (m)"
              {...navProps(i)}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

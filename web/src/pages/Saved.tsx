import { useRef } from "react";
import { Stack, Group, Title, Text, Loader, Center, Anchor } from "@mantine/core";
import { IconBookmark } from "@tabler/icons-react";
import { useQuery, keepPreviousData } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api, MessageOut } from "../api/client";
import { useListNav } from "../nav/useListNav";
import { fromState } from "../nav/origin";
import { messageHref } from "../lib/deepLink";
import { MessageCard } from "../components/MessageCard";
import { MediaViewerProvider } from "../components/MediaViewer";
import { useSaveToggle } from "../lib/useSaved";
import { relDate } from "../lib/dates";

// The Saved view: every bookmarked message, newest-saved first. `s` (or the
// card's bookmark button) un-saves the focused one, which drops it from the list
// immediately (optimistic) and on the next ["saved"] read.
//
// A card opens the message where it actually lives: In its thread, or in the
// chat feed for the un-threaded: Positioned on it. You save a message to come
// back to it, and a bookmark that returned you to the bottom of a chat and left
// you to find it was the one thing it had to do.
export default function SavedPage() {
  const { data, isLoading } = useQuery({
    queryKey: ["saved"],
    queryFn: () => api.saved(),
    placeholderData: keepPreviousData,
  });
  const { isSaved, toggle } = useSaveToggle();
  const navigate = useNavigate();

  // Drop anything optimistically un-saved right away (the server query
  // re-confirms on its next read).
  const messages = (data?.messages ?? []).filter((m) => isSaved(m));

  // Enter goes to the message. Its photo/video is still one click away on the
  // image itself (MessageMedia opens the lightbox), which is where you'd reach
  // for it anyway, and the lightbox keeps its ←/→ paging across the list.
  const toOf = (m: MessageOut) => ({
    to: messageHref(m),
    state: fromState("/saved"),
  });
  const openMedia = useRef<((msgId: number) => void) | null>(null);
  const { focusedIndex, navProps } = useListNav(messages, toOf, {
    storageKey: "saved",
    onSave: (m: MessageOut) => toggle(m.msg_id, !isSaved(m)),
  });

  return (
    <Stack>
      <div>
        <Title order={4}>
          Saved
          {data ? <Text span c="dimmed"> · {messages.length}</Text> : null}
        </Title>
        <Text size="sm" c="dimmed">
          Bookmarked messages. Press <b>s</b> (or the corner button) on any
          message to save it; press again to remove.
        </Text>
      </div>

      {isLoading ? (
        <Center mih={240}><Loader /></Center>
      ) : messages.length === 0 ? (
        <Center mih={200}>
          <Group gap={8} c="dimmed">
            <IconBookmark size={18} />
            <Text>No saved messages yet.</Text>
          </Group>
        </Center>
      ) : (
        <MediaViewerProvider messages={messages} openRef={openMedia}>
          <Stack gap="sm">
            {messages.map((m, i) => (
              // The whole card opens the message, like an interest hit. Its own
              // controls already stop the click (MessageActions, and the media
              // that opens the lightbox), so nothing inside is swallowed.
              <div
                key={m.msg_id}
                {...navProps(i)}
                onClick={(e) => {
                  navProps(i).onClick();
                  if (!e.defaultPrevented) navigate(messageHref(m), {
                    state: fromState("/saved"),
                  });
                }}
                style={{ cursor: "pointer" }}
              >
                <SavedCardHeader m={m} />
                <MessageCard
                  m={m}
                  focused={i === focusedIndex}
                  saved={isSaved(m)}
                  onToggleSave={() => toggle(m.msg_id, !isSaved(m))}
                />
              </div>
            ))}
          </Stack>
        </MediaViewerProvider>
      )}
    </Stack>
  );
}

// A small "which conversation · when" line above each saved message, linking
// back to its source (the raw message list for the chat).
function SavedCardHeader({ m }: { m: MessageOut }) {
  return (
    <Group gap={6} mb={4} wrap="nowrap">
      <Anchor
        component={Link}
        to={messageHref(m)}
        state={fromState("/saved")}
        size="xs"
        c="dimmed"
        lineClamp={1}
      >
        {m.chat_name ?? m.chat_id}
      </Anchor>
      <Text size="xs" c="dimmed">· {relDate(m.ts)}</Text>
    </Group>
  );
}

import {
  Stack, Group, Title, Text, Card, Loader, Center, SegmentedControl,
} from "@mantine/core";
import { Link, useSearchParams } from "react-router-dom";
import { SearchHit, SearchSort } from "../api/client";
import { useText } from "../lib/contacts";
import { hitHref, useSearch } from "../lib/search";
import { useListNav } from "../nav/useListNav";
import { focusRing } from "../nav/focusRing";
import { AskAll } from "../components/AskAll";
import { Snippet } from "../components/Snippet";
import { relDate, absDateTime } from "../lib/dates";

export default function SearchPage() {
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const sort: SearchSort = params.get("sort") === "recent" ? "recent" : "relevance";
  const setSort = (s: string) => {
    const next = new URLSearchParams(params);
    if (s === "recent") next.set("sort", "recent");
    else next.delete("sort");
    setParams(next, { replace: true });
  };

  // Sorting by date is done here, so flipping it re-asks nothing.
  const enabled = q.trim().length > 0;
  const { page, refining, loading, error } = useSearch(q);
  const byDate = (a: SearchHit, b: SearchHit) => b.ts - a.ts;
  const hits = sort === "recent" ? [...(page?.hits ?? [])].sort(byDate) : page?.hits ?? [];

  // A hit opens the MESSAGE where it lives: The conversation, centred and
  // flashed on it (stage 6), rather than the thread it was cut into.
  const toOf = (h: SearchHit) => hitHref(h.chat_id, h.msg_id, q);
  const { focusedIndex, navProps } = useListNav(hits, toOf, {
    storageKey: `search:${sort}:${q}`,
  });

  return (
    // The shell no longer pads or caps the pane (the conversation is
    // full-bleed), so a reading page sets its own column here.
    <Stack maw={540} mx="auto" p="md">
      <Group justify="space-between" align="flex-end">
        {/* Named for what this pane holds, not for the feature: The list pane
            beside it is showing the same query's chats (stage 6). */}
        <Title order={4}>
          Messages
          {q ? (
            <Text span c="dimmed"> · “{q}”{page ? ` · ${hits.length}` : ""}</Text>
          ) : null}
        </Title>
        <SegmentedControl
          size="xs"
          value={sort}
          onChange={setSort}
          data={[
            { label: "Best match", value: "relevance" },
            { label: "Recent", value: "recent" },
          ]}
        />
      </Group>
      {enabled && <AskAll key={q} q={q} />}
      {refining && (
        <Group gap={6}>
          <Loader size={12} />
          <Text size="xs" c="dimmed">Refining the matches…</Text>
        </Group>
      )}
      {!enabled ? (
        <Text c="dimmed">
          Type words, or describe what it was about, in the search box above.
        </Text>
      ) : !page && loading ? (
        <Center mih={240}><Loader /></Center>
      ) : !page && error ? (
        <Text c="red">Search failed. {error.message}</Text>
      ) : hits.length === 0 ? (
        <Text c="dimmed">{refining ? "Nothing yet." : "No matches."}</Text>
      ) : (
        <Stack gap="sm">
          {hits.map((h, i) => (
            <HitCard
              key={`${h.chat_id}:${h.msg_id}`} h={h} q={q} focused={i === focusedIndex}
              {...navProps(i)}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function HitCard(
  { h, q, focused, ...rest }: { h: SearchHit; q: string; focused: boolean },
) {
  const T = useText();
  return (
    // The whole card opens the message where it lives, so there is one target
    // rather than a card you read and a link you have to aim at.
    <Card
      component={Link}
      to={hitHref(h.chat_id, h.msg_id, q)}
      withBorder padding="sm" radius="md"
      style={{ color: "inherit", textDecoration: "none", ...focusRing(focused) }}
      {...rest}
    >
      <Group justify="space-between" mb={4} wrap="nowrap">
        <Text fw={600} size="sm" lineClamp={1}>{h.chat_name ?? h.chat_id}</Text>
        <Text size="xs" c="dimmed" title={absDateTime(h.ts)} style={{ flex: "none" }}>
          {relDate(h.ts)}
        </Text>
      </Group>
      {/* The best message with a little context. The context is dimmed, so the
          line the card opens on reads first. */}
      <Stack gap={2}>
        {h.lines.map((ln) => (
          <Text
            key={ln.msg_id} size="sm" lineClamp={3}
            c={ln.msg_id === h.msg_id ? undefined : "dimmed"}
            style={{ whiteSpace: "pre-wrap" }}
          >
            <Text span fw={600} size="sm">
              {ln.from_me ? "You" : T.name(ln.sender) || "Unknown"}:
            </Text>{" "}
            <Snippet text={ln.body} />
          </Text>
        ))}
      </Stack>
    </Card>
  );
}

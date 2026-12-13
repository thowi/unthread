import { Center, Group, Highlight, Loader, Stack, Text, Title } from "@mantine/core";
import { Fragment } from "react";
import { useQuery, keepPreviousData } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, ChatCard } from "../api/client";
import { useText } from "../lib/contacts";
import { useSearchQuery, hitHref, useSearch } from "../lib/search";
import { useListNav } from "../nav/useListNav";
import { useOpenChatId } from "../nav/openChat";
import { Avatar } from "../components/Avatar";
import { Snippet } from "../components/Snippet";
import { shortAge, absDateTime } from "../lib/dates";

// The list pane while a query is up: What the query reaches
// (the design port, stage 6). It replaces the chat list rather than
// filtering it, because a result is a different kind of row: It carries the
// text that matched and opens at that message, not at the newest one.
//
// A query reaches things three different WAYS, and they are not comparable, so
// they are shown as three sections rather than interleaved by date:
//
//   Chats             the name IS the query: "where's the Padel group?"
//   Groups in common  a PERSON of that name posts there. The message index knows
//                     nothing about this, and it is how you find the group you
//                     and someone are both in without remembering its name.
//   Messages          something someone wrote matches, by its words or by what
//                     it is about: The same one search the main pane shows
//                     (lib/search.useSearch), one row per chat at its best hit.
//
// A chat matching several ways is listed once, under the first that applies,
// its name is the strongest reason it is here, and keeps the snippet and count
// from the weaker ones, so nothing is lost by the section it landed in.
type Kind = "chat" | "group" | "message";

type Result = {
  kind: Kind;
  chat_id: string;
  name: string | null;
  ts: number | null;
  n: number;                 // matching passages; 0 when no text matched
  msg_id: number | null;     // the best match, which the row opens at
  snippet: string | null;    // null with no text match → show the chat's preview
  preview: string | null;
  people: string | null;     // "group" rows: who you have in common
};

const HEADINGS: Record<Kind, string> = {
  chat: "Chats",
  group: "Groups in common",
  message: "Messages",
};

function nameOf(c: ChatCard): string {
  return c.name ?? c.chat_id;
}

/** Where a row opens, which follows from WHY it is here. Only a `message` row
 *  was found by its text, so only that one opens at a message: The other two
 *  matched a name, and landing mid-history on a message that happens to carry
 *  the word as well is not what picking a chat out of a list asks for
 *  (feedback #2, 2026-08-25). The query rides along either way, so the results
 *  stay in the list pane beside whatever you opened.
 *
 *  A name row also asks for the chat WHOLE, because it can be one you have
 *  already finished with, and a chat with nothing open bounces you back to the
 *  list (feedback #4, 2026-08-26). */
const hrefOf = (q: string) => (r: Result) =>
  r.kind === "message"
    ? hitHref(r.chat_id, r.msg_id, q)
    : hitHref(r.chat_id, null, q, true);

export default function ChatResultsPage() {
  const q = useSearchQuery();
  const { data: chatData } = useQuery({
    queryKey: ["chats"],
    queryFn: () => api.chats(),
    placeholderData: keepPreviousData,
  });
  const { page, loading } = useSearch(q);
  const { data: people } = useQuery({
    queryKey: ["search-people", q],
    queryFn: () => api.searchPeople(q),
    enabled: q.length > 0,
    placeholderData: keepPreviousData,
  });

  // The search's hits, one per chat: Its best one, which comes first, and how
  // many passages of that chat matched. In the search's order, best first.
  const hits: {
    chat_id: string; chat_name: string | null; ts: number; n: number;
    msg_id: number; snippet: string;
  }[] = [];
  const byChat = new Map<string, (typeof hits)[number]>();
  for (const h of page?.hits ?? []) {
    const seen = byChat.get(h.chat_id);
    if (seen) {
      seen.n += 1;
      continue;
    }
    const line = h.lines.find((ln) => ln.msg_id === h.msg_id) ?? h.lines[0];
    const row = {
      chat_id: h.chat_id, chat_name: h.chat_name, ts: h.ts, n: 1,
      msg_id: h.msg_id, snippet: line?.body ?? "",
    };
    byChat.set(h.chat_id, row);
    hits.push(row);
  }
  const needle = q.toLowerCase();

  // Section 1. Titles are matched here rather than server-side because the chat
  // list is already loaded and holds every chat: The archive has hundreds, not
  // hundreds of thousands.
  const named = (chatData?.chats ?? [])
    .filter((c) => nameOf(c).toLowerCase().includes(needle))
    .sort((a, b) => (b.last_ts ?? 0) - (a.last_ts ?? 0));
  const taken = new Set(named.map((c) => c.chat_id));

  // Section 2. Skips whatever the name already caught.
  const common = (people?.groups ?? []).filter((g) => !taken.has(g.chat_id));
  for (const g of common) taken.add(g.chat_id);

  const results: Result[] = [
    ...named.map((c) => {
      const h = byChat.get(c.chat_id);
      return {
        kind: "chat" as const, chat_id: c.chat_id, name: c.name,
        ts: h?.ts ?? c.last_ts, n: h?.n ?? 0, msg_id: h?.msg_id ?? null,
        snippet: h?.snippet ?? null, preview: c.preview, people: null,
      };
    }),
    ...common.map((g) => ({
      kind: "group" as const, chat_id: g.chat_id, name: g.chat_name,
      ts: g.ts, n: g.n, msg_id: g.msg_id, snippet: null, preview: null,
      people: g.people,
    })),
    ...hits.filter((h) => !taken.has(h.chat_id)).map((h) => ({
      kind: "message" as const, chat_id: h.chat_id, name: h.chat_name,
      ts: h.ts, n: h.n, msg_id: h.msg_id, snippet: h.snippet, preview: null,
      people: null,
    })),
  ];

  // One cursor over every section: j/k walk the results, and a heading is
  // something they pass rather than something they stop on.
  const { focusedIndex, navProps } = useListNav(
    results, hrefOf(q), { storageKey: `search-chats:${q}` });
  const openChatId = useOpenChatId();

  return (
    <Stack gap="xs">
      <Group gap="sm" align="baseline">
        <Title order={3}>Results</Title>
        <Text c="dimmed" fz={13} lineClamp={1}>“{q}”</Text>
      </Group>

      {loading && results.length === 0 ? (
        <Center mih={240}><Loader /></Center>
      ) : results.length === 0 ? (
        <Text c="dimmed" ta="center" py={48} size="sm">
          Nothing matches “{q}”.
        </Text>
      ) : (
        <Stack gap={2}>
          {results.map((r, i) => (
            <Fragment key={r.chat_id}>
              {r.kind !== results[i - 1]?.kind && (
                <SectionHead
                  kind={r.kind}
                  n={results.filter((x) => x.kind === r.kind).length}
                />
              )}
              <ResultRow
                r={r}
                q={q}
                focused={i === focusedIndex}
                selected={r.chat_id === openChatId}
                {...navProps(i)}
              />
            </Fragment>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function SectionHead({ kind, n }: { kind: Kind; n: number }) {
  return (
    <Group gap={6} align="baseline" mt={10} mb={2} px={12}>
      <Text fz={11} fw={700} c="dimmed" tt="uppercase" style={{ letterSpacing: "0.06em" }}>
        {HEADINGS[kind]}
      </Text>
      <Text fz={11} c="dimmed">{n}</Text>
    </Group>
  );
}

function ResultRow({
  r, q, focused, selected, ...rest
}: { r: Result; q: string; focused: boolean; selected: boolean }) {
  const T = useText();
  return (
    <Link
      to={hrefOf(q)(r)}
      className="ut-card ut-row"
      data-focused={focused || undefined}
      style={{
        alignItems: "center", color: "inherit", display: "flex",
        borderRadius: "var(--mantine-radius-md)",
        gap: 12, padding: 12, textDecoration: "none",
        // Ring = the keyboard cursor, fill = the chat open beside the list.
        // Same rule as the chat list's own rows, which share this pane.
        background: selected ? "var(--ut-soft)" : undefined,
        boxShadow: focused ? "inset 0 0 0 2px var(--ut-ring)" : undefined,
      }}
      {...rest}
    >
      <Avatar id={r.chat_id} name={r.name} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <Group gap={8} align="baseline" wrap="nowrap">
          {/* The title carries the highlight too, so a name match doesn't read
              as a row that matched for no visible reason. */}
          <Highlight
            fw={600} lineClamp={1} highlight={q}
            highlightStyles={{ background: "var(--ut-soft)", color: "var(--ut-deep)" }}
            style={{ flex: 1, minWidth: 0 }}
          >
            {r.name ?? r.chat_id}
          </Highlight>
          {r.n > 1 && (
            <Text
              span
              title={r.kind === "group"
                ? `${r.n} messages from them here`
                : `${r.n} matching conversations`}
              style={{
                alignSelf: "center", background: "var(--ut-chip)",
                borderRadius: "var(--mantine-radius-xs)",
                color: "var(--ut-muted)", flex: "none", fontSize: 10.5,
                fontWeight: 700, padding: "1px 8px",
              }}
            >
              {r.n}
            </Text>
          )}
          <Text size="xs" c="dimmed" title={absDateTime(r.ts)} style={{ flex: "none" }}>
            {r.ts ? shortAge(r.ts) : "·"}
          </Text>
        </Group>
        <Text fz={13} c="dimmed" lineClamp={2} mt={2}>
          {/* A "groups in common" row is here because of a person, so the person
              is what the second line has to name: A preview of the group's last
              message would leave the reader guessing why it matched. */}
          {r.people
            ? <Highlight
                component="span" highlight={q}
                highlightStyles={{ background: "var(--ut-soft)", color: "var(--ut-deep)" }}
              >
                {r.people}
              </Highlight>
            : r.snippet
              ? <Snippet text={r.snippet} />
              : T.body(r.preview) || <Text span fs="italic">media</Text>}
        </Text>
      </div>
    </Link>
  );
}

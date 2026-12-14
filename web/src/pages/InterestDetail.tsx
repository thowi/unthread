import { useCallback, useRef, useState } from "react";
import {
  Stack, Group, Title, Text, Loader, Center, Card, Anchor, Badge, Switch,
  ActionIcon, Tooltip, Collapse, Table, Button, Modal, Textarea,
} from "@mantine/core";
import {
  IconArchive, IconArrowLeft, IconThumbDown, IconThumbUp, IconBug,
} from "@tabler/icons-react";
import { notifications } from "@mantine/notifications";
import { useQuery, useMutation, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, HitCard, InterestDetail, MessageOut } from "../api/client";
import { useText } from "../lib/contacts";
import { messageHref } from "../lib/deepLink";
import { optimisticEdit } from "../lib/optimistic";
import { useTriageMutation, invalidateTriage, TRIAGE_KEYS } from "../lib/triage";
import { showUndoable } from "../lib/undo";
import { useListNav, NavTarget } from "../nav/useListNav";
import { fromState } from "../nav/origin";
import { focusRing } from "../nav/focusRing";
import { MessageCard } from "../components/MessageCard";
import { MediaViewerProvider } from "../components/MediaViewer";
import { relDate } from "../lib/dates";

// One interest's feed: every accepted message, grouped into cards with the
// conversation around it. Marking a card "not relevant" is what makes quality
// measurable.
export default function InterestDetailPage() {
  const { id } = useParams();
  const interestId = Number(id);
  const [archived, setArchived] = useState(false);
  const [debug, setDebug] = useState(false);
  const { data, isLoading } = useQuery({
    queryKey: ["interest", interestId, archived],
    queryFn: () => api.interest(interestId, archived),
    placeholderData: keepPreviousData,
    // A new, reworded or just-opened interest is being judged right now, so poll
    // until it settles. Cards land in batches of 20, so the feed fills in as it
    // goes.
    refetchInterval: (q) => (q.state.data?.judging ? 2000 : false),
  });
  const cards = data?.cards ?? [];

  // Every message across every card, so the lightbox can page through them all.
  const allMessages = cards.flatMap((c) => c.messages);
  const openMedia = useRef<((msgId: number) => void) | null>(null);
  const toOf = (c: HitCard) => threadTo(c, interestId);
  const archive = useArchiveHit(interestId);
  const onArchive = useCallback(
    (c: HitCard) => archive.mutate(c.match_ids), [archive]);
  const { focusedIndex, navProps } = useListNav(cards, toOf, {
    storageKey: `interest:${interestId}`,
    upHref: "/interests",
    onArchive,
    onToggleArchived: () => setArchived((a) => !a),
  });

  if (isLoading) return <Center mih={240}><Loader /></Center>;
  if (!data) return <Text>Interest not found.</Text>;

  return (
    // The shell no longer pads or caps the pane (the conversation is
    // full-bleed), so a reading page sets its own column here.
    <Stack maw={540} mx="auto" p="md">
      <div>
        <Anchor component={Link} to="/interests" size="sm">
          <Group gap={4}><IconArrowLeft size={14} /> Interests</Group>
        </Anchor>
        <Group justify="space-between" align="flex-start" mt={4}>
          <div>
            <Title order={4}>
              {/* Un-named until the model produces one (server._name_unnamed).
                  The count still needs a home, so it carries the line on its
                  own and the description below says what this is. */}
              {data.label ? <>{data.label}<Text span c="dimmed"> · </Text></> : null}
              <Text span c="dimmed">{data.n_hits}</Text>
              {/* What the toggle is withholding. A feed that reads as thin is
                  usually a feed that has been dealt with, and the count is the
                  difference between the two. */}
              {!archived && data.n_archived > 0 ? (
                <Text span c="dimmed" size="sm" fw={400}>
                  {" "}+ {data.n_archived} archived
                </Text>
              ) : null}
              {/* The count is still climbing, so say so rather than let it look
                  like the final answer. */}
              {data.judging ? <Loader size={12} ml={8} /> : null}
            </Title>
            {data.description ? (
              <Text size="sm" c="dimmed">{data.description}</Text>
            ) : null}
          </div>
          <Group gap="xs">
            <Switch
              checked={archived}
              onChange={(e) => setArchived(e.currentTarget.checked)}
              label="Archived"
              size="sm"
            />
            {/* Edit lives on the list card, next to delete: Tuning the prose is
                something you decide while scanning the list, not in here. */}
            <Tooltip label="Retrieval internals (temporary)">
              <ActionIcon
                variant={debug ? "filled" : "subtle"}
                color="gray"
                onClick={() => setDebug((d) => !d)}
                aria-label="Toggle debug panel"
              >
                <IconBug size={16} />
              </ActionIcon>
            </Tooltip>
          </Group>
        </Group>
      </div>

      <Collapse in={debug}>
        <DebugPanel interestId={interestId} version={data.version} />
      </Collapse>

      {data.preview ? (
        <PreviewBar id={interestId} cap={data.preview_cap} />
      ) : null}

      {data.judging && cards.length === 0 ? (
        <Center mih={200}>
          <Group gap="xs">
            <Loader size="sm" />
            <Text c="dimmed">Looking for matches…</Text>
          </Group>
        </Center>
      ) : cards.length === 0 ? (
        <Center mih={200}>
          <Stack gap="xs" align="center" maw={440}>
            <Text c="dimmed" ta="center">
              {data.expand_failed
                ? "Couldn't work out what to search for, so nothing was looked up. Rewording won't help: It retries tonight, or right now if you edit the description."
                : /* Found plenty, all of it dealt with. Saying "nothing
                     matched" here sends the reader to reword prose that was
                     never the problem. */
                  !archived && data.n_archived > 0
                ? `All ${data.n_archived} matching ${data.n_archived === 1 ? "message is" : "messages are"} archived or snoozed. Archiving a whole chat marks everything in it, so a search back through old conversations can land entirely behind that.`
                : data.preview
                ? "Nothing in the sample matched, so this one is probably not worth tracking."
                : "Nothing matched. Try rewording the description: it is what the judge reads."}
            </Text>
            {!archived && data.n_archived > 0 ? (
              <Button size="compact-sm" variant="light"
                      onClick={() => setArchived(true)}>
                Show them
              </Button>
            ) : null}
          </Stack>
        </Center>
      ) : (
        <MediaViewerProvider messages={allMessages} openRef={openMedia}>
          <Stack gap="md">
            {cards.map((c, i) => (
              <HitCardView
                key={`${c.chat_id}:${c.ts}`}
                c={c}
                interestId={interestId}
                focused={i === focusedIndex}
                debug={debug}
                onArchive={() => onArchive(c)}
                {...navProps(i)}
              />
            ))}
          </Stack>
        </MediaViewerProvider>
      )}

    </Stack>
  );
}

/** Where a hit card drills in, carrying where it drilled in FROM. The thread view
 *  is reachable from Chats and from here, and "up" has to climb back the way you
 *  came: See nav/origin.
 *
 *  It lands on the first matched MESSAGE, not merely on the thread. A hit is one
 *  message the judge accepted inside a conversation that may run for hours. The
 *  card shows it with its neighbours precisely because it needs them to be read,
 *  and opening the thread at its newest message loses the thing you clicked. The
 *  un-threaded majority used to open nothing at all: They have no thread, so
 *  they go to the chat feed at that message instead. */
function threadTo(c: HitCard, interestId: number): NavTarget | null {
  const msgId = c.match_ids[0];
  if (msgId == null) return null;
  return {
    to: messageHref({ chat_id: c.chat_id, thread_id: c.thread_id, msg_id: msgId }),
    state: fromState(`/interests/${interestId}`),
  };
}

// Archiving a card marks its MATCHED messages, the narrowest scope triage has.
// Not the thread: Most interest hits are in chats that never get threaded, which
// is the whole reach Interests exists for, and a thread-scoped archive was silent
// on all of them. Not the chat either: That would bury months of unrelated
// conversation to dismiss one card.
function useArchiveHit(interestId: number) {
  const qc = useQueryClient();
  return useTriageMutation({
    mutationFn: (msgIds: number[]) => api.archiveMessages(msgIds),
    cancelKeys: [["interest", interestId]],
    invalidateKeys: TRIAGE_KEYS,
    drop: (msgIds) => optimisticEdit<InterestDetail>(
      qc, ["interest", interestId],
      (d) => ({ ...d, cards: d.cards.filter((c) => c.match_ids[0] !== msgIds[0]) })),
    onDone: (_r, msgIds) =>
      showUndoable("Archived",
        () => api.unarchiveMessages(msgIds).then(() => invalidateTriage(qc))),
    onFail: () =>
      notifications.show({ color: "red", message: "Couldn't archive",
                           autoClose: 2500 }),
  });
}

// A suggestion's feed is a capped sample, so say so before the reader reads the
// count as the whole answer, and put the two decisions right under it: Seeing
// what a subject actually collects is the point of opening one.
function PreviewBar({ id, cap }: { id: number; cap: number }) {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const refresh = () => qc.invalidateQueries({ queryKey: ["interests"] });
  const track = useMutation({
    mutationFn: () => api.trackInterest(id),
    // Stay on the page: Tracking starts a full first pass, and watching the rest
    // of the archive land is the reward for taking it up.
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["interest", id] });
      void refresh();
    },
  });
  const dismiss = useMutation({
    mutationFn: () => api.dismissInterest(id),
    onSuccess: () => {
      void refresh();
      navigate("/interests");
      showUndoable("Suggestion dismissed",
        () => api.undismissInterest(id).then(refresh));
    },
  });

  return (
    <Card withBorder padding="sm" radius="md" bg="var(--mantine-color-default-hover)">
      <Text size="sm">
        A suggestion. This is a sample of the {cap} most recent matches, not the
        whole archive.
      </Text>
      <Group gap="xs" mt="sm">
        <Button size="compact-xs" variant="light" onClick={() => track.mutate()}
                loading={track.isPending}>
          Track it
        </Button>
        <Button size="compact-xs" variant="subtle" color="gray"
                onClick={() => dismiss.mutate()} loading={dismiss.isPending}>
          Not interested
        </Button>
      </Group>
    </Card>
  );
}

interface HitProps {
  c: HitCard;
  interestId: number;
  focused: boolean;
  debug: boolean;
  onArchive: () => void;
  // navProps' cursor-sync click. Taken by name rather than left in `...rest`,
  // where it would land on the Card AFTER our own onClick and silently replace
  // it: The card would highlight and go nowhere.
  onClick?: () => void;
}

function HitCardView({
  c, interestId, focused, debug, onArchive, onClick, ...rest
}: HitProps) {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [asking, setAsking] = useState(false);
  const rate = useMutation({
    mutationFn: (v: { relevant: boolean | null; reason?: string }) =>
      api.rateHit(interestId, c.match_ids, v.relevant, v.reason),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["interest", interestId] }),
  });
  const matches = new Set(c.match_ids);
  // Clicking the active verdict again clears it, so a mis-tap is recoverable.
  // Thumbs DOWN asks why first: The label says a verdict was wrong, and only the
  // sentence says what about it was, which is what a prompt or term change
  // actually gets written against.
  const up = () => rate.mutate({ relevant: c.relevant === true ? null : true });
  const down = () => {
    if (c.relevant === false) rate.mutate({ relevant: null });
    else setAsking(true);
  };
  const to = threadTo(c, interestId);
  // The whole card drills in, so every control inside it has to stop its own
  // click: Including MessageCard's media, which opens the lightbox.
  const act = (fn: () => void) => (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    fn();
  };

  return (
    <>
    <Card
      withBorder
      padding="sm"
      radius="md"
      style={{ ...focusRing(focused), cursor: to ? "pointer" : undefined }}
      onClick={() => {
        onClick?.();
        if (to) navigate(to.to, { state: to.state });
      }}
      {...rest}
    >
      {/* minWidth:0 lets the chat name truncate instead of squeezing the
          controls; without it a long group name pushes the date into a
          two-line wrap on a phone. */}
      <Group justify="space-between" mb={6} wrap="nowrap">
        <Group gap={6} wrap="nowrap" style={{ minWidth: 0 }}>
          <Text size="sm" fw={600} lineClamp={1}>{c.chat_name ?? c.chat_id}</Text>
          {c.match_ids.length > 1 ? (
            <Badge size="xs" variant="light" style={{ flexShrink: 0 }}>
              {c.match_ids.length}
            </Badge>
          ) : null}
        </Group>
        <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
          <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }}>
            {relDate(c.ts)}
          </Text>
          <Tooltip label="Relevant">
            <ActionIcon
              variant={c.relevant === true ? "filled" : "subtle"}
              color="brand"
              onClick={act(up)}
              aria-label="Mark relevant"
            >
              <IconThumbUp size={16} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label={c.relevant === false ? "Clear" : "Not relevant"}>
            <ActionIcon
              variant={c.relevant === false ? "filled" : "subtle"}
              color="red"
              onClick={act(down)}
              aria-label="Mark not relevant"
            >
              <IconThumbDown size={16} />
            </ActionIcon>
          </Tooltip>
          <Tooltip label="Archive (e)">
            <ActionIcon
              variant="subtle"
              color="gray"
              onClick={act(onArchive)}
              aria-label="Archive these messages"
            >
              <IconArchive size={16} />
            </ActionIcon>
          </Tooltip>
        </Group>
      </Group>

      <Stack gap={6}>
        {c.messages.map((m) => (
          <ContextMessage key={m.msg_id} m={m} matched={matches.has(m.msg_id)} />
        ))}
      </Stack>

      {c.feedback_reason ? (
        <Text size="xs" c="red" mt={8}>not relevant: {c.feedback_reason}</Text>
      ) : null}
      {debug && c.reason ? (
        <Text size="xs" c="dimmed" fs="italic" mt={8}>judge: {c.reason}</Text>
      ) : null}

    </Card>
    {/* Outside the Card on purpose. Mantine portals the modal out of the DOM,
        but a click inside it still bubbles up the REACT tree, so a Save nested
        under the card fired the card's onClick and drilled into the thread. */}
    <NotRelevantModal
      opened={asking}
      onClose={() => setAsking(false)}
      onSubmit={(reason) => rate.mutate({ relevant: false, reason })}
    />
    </>
  );
}

// Context messages are dimmed so the eye lands on the match. The matched ones
// render as normal message bubbles.
//
// Runs the body through the same T.body() every other text surface uses: It
// turns the `<br>` some messages carry into a real newline (which pre-wrap then
// renders) and resolves @-mention ids to names. Rendered raw, this was the one
// place in the app that showed people markup.
function ContextMessage({ m, matched }: { m: MessageOut; matched: boolean }) {
  const T = useText();
  if (matched) return <MessageCard m={m} focused={false} />;
  return (
    <Text size="xs" c="dimmed" lineClamp={2} pl="xs" style={{ whiteSpace: "pre-wrap" }}>
      <Text span fw={500}>{m.from_me ? "You" : T.name(m.sender) || "Unknown"}: </Text>
      {T.body(m.body) || (m.is_media ? "(media)" : "")}
    </Text>
  );
}

// Why this card is wrong, in the reader's own words. Optional: "skip" still
// records the thumbs-down, because a label refused for want of a sentence is a
// label not given, and the labels are what decision 13 gates everything on.
function NotRelevantModal({ opened, onClose, onSubmit }: {
  opened: boolean;
  onClose: () => void;
  onSubmit: (reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const submit = () => {
    onSubmit(reason.trim());
    setReason("");
    onClose();
  };

  return (
    <Modal opened={opened} onClose={onClose} title="Not relevant" size="md" centered>
      <Stack>
        <Textarea
          label="What's wrong with it?"
          description="Which word pulled it in, or what the judge misread. Optional, and it's what a prompt fix gets written against."
          placeholder="“espresso martini” is about the bill, not coffee."
          autosize
          minRows={2}
          value={reason}
          onChange={(e) => setReason(e.currentTarget.value)}
          data-autofocus
        />
        <Group justify="flex-end">
          <Button variant="subtle" onClick={submit}>Skip</Button>
          <Button onClick={submit} disabled={!reason.trim()}>Save</Button>
        </Group>
      </Stack>
    </Modal>
  );
}


// Temporary. Terms and per-term yield are retrieval internals a reader should
// not need to understand. This exists to iterate on quality and comes out once
// it settles (decision 15).
function DebugPanel({ interestId, version }: { interestId: number; version: number }) {
  const { data, isLoading, refetch, isFetching } = useQuery({
    queryKey: ["interest-terms", interestId],
    queryFn: () => api.interestTerms(interestId),
    enabled: false,
  });

  return (
    <Card withBorder padding="sm" radius="md" mb="sm" bg="var(--mantine-color-default-hover)">
      <Group justify="space-between" mb="xs">
        <Text size="sm" fw={600}>Search terms · v{version}</Text>
        <Button size="compact-xs" variant="light" onClick={() => void refetch()}
                loading={isLoading || isFetching}>
          Load
        </Button>
      </Group>
      <Text size="xs" c="dimmed" mb="xs">
        <b>only</b> is the accepts no other term catches and <b>cost</b> the
        messages no other term sent to the judge: what dropping this term gives
        up, against what it saves. A low rate alone may just be overlap. The
        nightly pass drops a term on those two, not on the rate.
      </Text>
      {!data ? null : (
        <Table striped withTableBorder fz="xs" style={{ overflowX: "auto" }}>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>term</Table.Th>
              <Table.Th ta="right">judged</Table.Th>
              <Table.Th ta="right">kept</Table.Th>
              <Table.Th ta="right">rate</Table.Th>
              <Table.Th ta="right">only</Table.Th>
              <Table.Th ta="right">cost</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {data.map((t) => (
              <Table.Tr key={t.term}>
                <Table.Td>{t.term}</Table.Td>
                <Table.Td ta="right">{t.judged}</Table.Td>
                <Table.Td ta="right">{t.accepted}</Table.Td>
                <Table.Td ta="right">
                  {t.judged ? `${Math.round((100 * t.accepted) / t.judged)}%` : "·"}
                </Table.Td>
                <Table.Td ta="right">{t.only}</Table.Td>
                <Table.Td ta="right">{t.cost}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
    </Card>
  );
}

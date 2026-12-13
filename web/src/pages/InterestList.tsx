import { useState } from "react";
import {
  Stack, Group, Title, Text, Loader, Center, Card, Badge, Button, Modal,
  Textarea, Switch,
} from "@mantine/core";
import { IconTargetArrow, IconPlus } from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { Link, useNavigate } from "react-router-dom";
import { api, InterestCard, InterestPage } from "../api/client";
import { CardActions } from "../components/CardActions";
import { optimisticEdit } from "../lib/optimistic";
import { useTriageMutation } from "../lib/triage";
import { showUndoable } from "../lib/undo";
import { useListNav } from "../nav/useListNav";
import { focusRing } from "../nav/focusRing";
import { relDate } from "../lib/dates";

// The Interests view: things you've said you always want to see, matched across
// the whole archive rather than only the threaded chats a Topic can reach.
export default function InterestListPage() {
  const [archived, setArchived] = useState(false);
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<InterestCard | null>(null);
  const [deleting, setDeleting] = useState<InterestCard | null>(null);
  const { data, isLoading } = useQuery({
    queryKey: ["interests", archived],
    queryFn: () => api.interests(archived),
    placeholderData: keepPreviousData,
    // Keep the counts moving while any pass is still judging. Suggestions count:
    // opening one starts a preview, and its card shows the tally when it lands.
    refetchInterval: (q) =>
      [...(q.state.data?.interests ?? []), ...(q.state.data?.suggestions ?? [])]
        .some((i) => i.judging) ? 2000 : false,
  });
  const interests = data?.interests ?? [];
  const suggestions = data?.suggestions ?? [];

  // One nav list over both tiers: They are separate headings but a single column
  // to the eye, so j/k should run straight from the last tracked interest into
  // the suggestions rather than stop at the seam.
  const rows = [...interests, ...suggestions];
  const toOf = (i: InterestCard) => `/interests/${i.interest_id}`;
  const { focusedIndex, navProps } = useListNav(rows, toOf, {
    storageKey: "interests",
    onToggleArchived: () => setArchived((a) => !a),
  });

  const qc = useQueryClient();
  const refresh = () => qc.invalidateQueries({ queryKey: ["interests"] });
  const failToast = (verb: string) =>
    notifications.show({ color: "red", message: `Couldn't ${verb}`, autoClose: 2500 });
  // Both verbs leave you on this list while editing it, so both need the triage
  // race guard: Without it a refetch already in flight lands after the optimistic
  // edit and puts the card straight back.
  const track = useTriageMutation({
    mutationFn: (id: number) => api.trackInterest(id),
    cancelKeys: [["interests"]],
    invalidateKeys: [["interests"]],
    // Move the card into the tracked list rather than let it vanish and reappear.
    // Tracking starts a capped first pass, so it shows as judging until hits land
    // - which is also what turns the poll above back on.
    drop: (id) => optimisticEdit<InterestPage>(qc, ["interests"], (d) => {
      const it = d.suggestions.find((s) => s.interest_id === id);
      if (!it) return d;
      return {
        ...d,
        interests: [...d.interests, { ...it, subscribed: true, judging: true }],
        total: d.total + 1,
        suggestions: d.suggestions.filter((s) => s.interest_id !== id),
      };
    }),
    onFail: () => failToast("track that"),
  });
  const dismiss = useTriageMutation({
    mutationFn: (id: number) => api.dismissInterest(id),
    cancelKeys: [["interests"]],
    invalidateKeys: [["interests"]],
    drop: (id) => optimisticEdit<InterestPage>(qc, ["interests"], (d) =>
      d.suggestions.some((s) => s.interest_id === id)
        ? { ...d, suggestions: d.suggestions.filter((s) => s.interest_id !== id) }
        : d),
    // Undoable because the server-side mark is permanent: Without a way back, one
    // mis-tap retires the subject for good.
    onDone: (_r, id) =>
      showUndoable("Suggestion dismissed",
        () => api.undismissInterest(id).then(refresh)),
    onFail: () => failToast("dismiss that"),
  });
  // No undo: the server drops the terms, every cached verdict, and the reader's
  // relevant / not-relevant marks with it. That is what the confirm is for.
  const remove = useTriageMutation({
    mutationFn: (id: number) => api.deleteInterest(id),
    cancelKeys: [["interests"]],
    invalidateKeys: [["interests"], ["counts"]],
    drop: (id) => {
      setDeleting(null);
      return optimisticEdit<InterestPage>(qc, ["interests"], (d) => ({
        ...d,
        interests: d.interests.filter((i) => i.interest_id !== id),
        total: Math.max(0, d.total - 1),
      }));
    },
    onFail: () => failToast("delete that"),
  });

  return (
    <Stack>
      <Group justify="space-between" align="flex-start">
        <div>
          <Title order={4}>
            Interests
            {data ? <Text span c="dimmed"> · {interests.length}</Text> : null}
          </Title>
          <Text size="sm" c="dimmed">
            Things you always want to see. Matched across every chat, including
            the ones that never get threaded.
          </Text>
        </div>
        <Group gap="xs">
          <Switch
            checked={archived}
            onChange={(e) => setArchived(e.currentTarget.checked)}
            label="Archived"
            size="sm"
          />
          <Button
            size="xs"
            variant="light"
            leftSection={<IconPlus size={14} />}
            onClick={() => setAdding(true)}
          >
            Add
          </Button>
        </Group>
      </Group>

      {isLoading ? (
        <Center mih={240}><Loader /></Center>
      ) : interests.length === 0 ? (
        // Don't hold 200px of empty space above the suggestions when they are
        // the only thing to act on, which is exactly the first-run case.
        <Center mih={suggestions.length ? 80 : 200}>
          <Group gap={8} c="dimmed">
            <IconTargetArrow size={18} />
            <Text>No interests yet.</Text>
          </Group>
        </Center>
      ) : (
        <Stack gap="sm">
          {interests.map((it, i) => (
            <InterestRow
              key={it.interest_id}
              it={it}
              focused={i === focusedIndex}
              onEdit={() => setEditing(it)}
              onDelete={() => setDeleting(it)}
              {...navProps(i)}
            />
          ))}
        </Stack>
      )}

      {suggestions.length > 0 && (
        <>
          <div>
            <Title order={5}>Suggested</Title>
            <Text size="sm" c="dimmed">
              Subjects that keep coming up in your chats. Open one to see a
              sample of what it would collect.
            </Text>
          </div>
          <Stack gap="sm">
            {suggestions.map((it, i) => (
              <SuggestionRow
                key={it.interest_id}
                it={it}
                focused={interests.length + i === focusedIndex}
                onTrack={() => track.mutate(it.interest_id)}
                onDismiss={() => dismiss.mutate(it.interest_id)}
                {...navProps(interests.length + i)}
              />
            ))}
          </Stack>
        </>
      )}

      <AddInterestModal opened={adding} onClose={() => setAdding(false)} />
      <EditInterestModal
        opened={editing !== null}
        onClose={() => setEditing(null)}
        interest={editing}
      />
      <Modal
        opened={deleting !== null}
        onClose={() => setDeleting(null)}
        title="Delete interest"
        centered
        size="sm"
      >
        <Stack gap="md">
          <Text size="sm">
            {/* Un-named interests exist (see server._name_unnamed), and a
                confirmation with a blank in it is not a confirmation. */}
            Delete <b>{deleting?.label ?? deleting?.description}</b>? This also
            discards its matches and your relevant / not-relevant marks. Nothing
            is removed from your chats, and there is no undo.
          </Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setDeleting(null)}>Cancel</Button>
            <Button
              color="red"
              data-autofocus
              loading={remove.isPending}
              onClick={() => deleting && remove.mutate(deleting.interest_id)}
            >
              Delete
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

// A count of 0 is an answer. This is a fault. They read identically otherwise,
// and only one of them is the reader's to do anything about: The detail page
// says which. Kept out of the count badge so it can't be read as "0 matches".
function FailedBadge() {
  return <Badge size="sm" variant="light" color="red">no search</Badge>;
}

function InterestRow({ it, focused, onEdit, onDelete, ...rest }: {
  it: InterestCard;
  focused: boolean;
  onEdit: () => void;
  onDelete: () => void;
}) {
  return (
    <Card
      component={Link}
      to={`/interests/${it.interest_id}`}
      withBorder
      padding="sm"
      radius="md"
      className="ut-card"
      data-focused={focused || undefined}
      style={{ ...focusRing(focused), position: "relative" }}
      {...rest}
    >
      {/* Editing the prose IS how an interest is tuned, so it belongs where you
          scan the list and notice one is off, not one click deeper. */}
      <CardActions always onEdit={onEdit} onDelete={onDelete} />
      {/* Clear the pinned buttons: This row carries content on both sides. */}
      <Group justify="space-between" wrap="nowrap" pr={72}>
        {/* No title until one is generated (see server._name_unnamed). Rendering
            a placeholder, or the prose cut down to title length, only puts
            something in the slot that is worse than the description below it. */}
        <Text fw={600} lineClamp={1}>{it.label}</Text>
        <Group gap="xs" wrap="nowrap">
          {/* Dropped on narrow screens: The pinned buttons already take 68px of
              this row, and the list is ordered by recency regardless. */}
          {it.last_ts ? (
            <Text size="xs" c="dimmed" visibleFrom="sm">{relDate(it.last_ts)}</Text>
          ) : null}
          {it.judging ? (
            <Loader size={14} />
          ) : it.expand_failed ? (
            <FailedBadge />
          ) : (
            // How much is waiting, and nothing about what I have looked at. The
            // count used to be split into "12 new of 1249" against a watermark
            // that merely opening the page moved: The one place in this app
            // that tracked viewed rather than archived.
            <Badge size="sm" variant="light" color="gray">{it.n_hits}</Badge>
          )}
        </Group>
      </Group>
      {it.description ? (
        <Text size="sm" c="dimmed" lineClamp={2} mt={4}>{it.description}</Text>
      ) : null}
    </Card>
  );
}

interface Props {
  it: InterestCard;
  focused: boolean;
  onTrack: () => void;
  onDismiss: () => void;
}

// A candidate from the nightly clustering. Opening it judges a capped sample so
// you can see what it would actually collect before committing to it, which is
// the only way to tell a good suggestion from a plausible-sounding one.
function SuggestionRow({ it, focused, onTrack, onDismiss, ...rest }: Props) {
  // The buttons sit inside the card's own link, so their clicks have to stop
  // there or acting on a suggestion would navigate into it as a side effect.
  const act = (fn: () => void) => (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    fn();
  };
  return (
    <Card
      component={Link}
      to={`/interests/${it.interest_id}`}
      withBorder
      padding="sm"
      radius="md"
      style={focusRing(focused)}
      {...rest}
    >
      <Group justify="space-between" wrap="nowrap">
        <Text fw={600} lineClamp={1}>{it.label}</Text>
        {it.judging ? <Loader size={14} />
          : it.expand_failed ? <FailedBadge />
          : it.n_hits ? (
            <Badge size="sm" variant="light" color="gray">{it.n_hits}</Badge>
          ) : null}
      </Group>
      {it.description ? (
        <Text size="sm" c="dimmed" lineClamp={2} mt={4}>{it.description}</Text>
      ) : null}
      <Group gap="xs" mt="sm">
        <Button size="compact-xs" variant="light" onClick={act(onTrack)}>Track</Button>
        <Button size="compact-xs" variant="subtle" color="gray" onClick={act(onDismiss)}>
          Not interested
        </Button>
      </Group>
    </Card>
  );
}

// Ordinary sentences and exclusions both work, because the text goes to a judge
// that reads it per message. What does NOT work is the thing a search box invites
// you to try: There is no AND/OR/quote parser. And the same text drives the FTS
// expansion, so prose with no word anyone would type retrieves nothing and shows
// up empty.
//
// The "Not:" half is called out because it is the ONE lever (decision 25): the
// judge reads this prose and nothing else, so a wrong match is fixed here or not
// at all. It is also what the measured scores say: Every interest with an
// exclusion scored well, and the two without were the two worst.
const PROSE_HINT =
  "Plain sentences, and name at least one word people actually type. End with " +
  "“Not: …” for the near-misses that use the same words, " +
  "that is what sharpens an interest most.";

// Rewording is how an interest is tuned, and the prose IS the judge's
// instruction, so the server bumps `version` on a change, which discards every
// cached verdict and starts a fresh capped pass. Say that before the feed empties
// itself, or it reads as having broken the interest.
function EditInterestModal({ opened, onClose, interest }: {
  opened: boolean;
  onClose: () => void;
  interest: InterestCard | null;
}) {
  const [description, setDescription] = useState<string | null>(null);
  const qc = useQueryClient();
  const save = useMutation({
    mutationFn: () => api.updateInterest(interest!.interest_id, text),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["interest", interest!.interest_id] });
      void qc.invalidateQueries({ queryKey: ["interests"] });
      setDescription(null);
      onClose();
    },
  });
  // Null means untouched, so the box follows the server until the first keystroke
  // and a re-open after saving doesn't show the old prose back.
  const text = description ?? interest?.description ?? "";
  const reworded = text.trim() !== (interest?.description ?? "").trim();

  return (
    <Modal opened={opened} onClose={onClose} title="Edit interest">
      <Stack>
        <Textarea
          label="What you want to see"
          description={PROSE_HINT}
          autosize
          minRows={3}
          value={text}
          onChange={(e) => setDescription(e.currentTarget.value)}
          data-autofocus
        />
        {reworded ? (
          <Text size="xs" c="dimmed">
            Rewording re-runs the search and re-names the interest: the feed
            empties and refills over the next few seconds, with older matches
            following overnight. Your relevant / not-relevant marks are kept.
          </Text>
        ) : null}
        <Group justify="flex-end">
          <Button variant="subtle" onClick={onClose}>Cancel</Button>
          <Button
            onClick={() => save.mutate()}
            loading={save.isPending}
            disabled={!text.trim() || !reworded}
          >
            Save
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

// Creating an interest starts a capped first pass over the newest candidates, so
// the feed fills in over the next few seconds. Jump straight to it: Watching the
// matches arrive is what tells you whether the description was any good.
function AddInterestModal({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const [description, setDescription] = useState("");
  const qc = useQueryClient();
  const navigate = useNavigate();
  const create = useMutation({
    mutationFn: () => api.createInterest(description),
    onSuccess: (it) => {
      void qc.invalidateQueries({ queryKey: ["interests"] });
      setDescription("");
      onClose();
      navigate(`/interests/${it.interest_id}`);
    },
  });

  return (
    <Modal opened={opened} onClose={onClose} title="Add an interest">
      <Stack>
        <Textarea
          label="What you want to see"
          description={PROSE_HINT}
          placeholder="Flats or rooms actually being offered or sublet in Lisbon. Not: general chat about housing, moving, or someone's existing flat."
          autosize
          minRows={3}
          value={description}
          onChange={(e) => setDescription(e.currentTarget.value)}
          data-autofocus
        />
        <Text size="xs" c="dimmed">
          The most recent matches appear in a few seconds. Older ones fill in
          overnight.
        </Text>
        <Group justify="flex-end">
          <Button variant="subtle" onClick={onClose}>Cancel</Button>
          <Button
            onClick={() => create.mutate()}
            loading={create.isPending}
            disabled={!description.trim()}
          >
            Add
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

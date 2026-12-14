import {
  ActionIcon, Badge, Button, Center, Group, Loader, Modal, Stack, Text,
  Textarea, Tooltip,
} from "@mantine/core";
import { memo, useCallback, useEffect, useRef, useState } from "react";
import { useMediaQuery } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  IconAlarmSnooze, IconArchive, IconArrowDown, IconArrowLeft, IconArrowUp,
  IconBell, IconBellOff, IconFlag,
} from "@tabler/icons-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, canEdit, MessageOut } from "../api/client";
import { dropThreadFromFeed } from "../lib/optimistic";
import { useContactNames, resolveMentions } from "../lib/contacts";
import { soleLink } from "../lib/linkify";
import { toggleAudio } from "../lib/media";
import { dayLabel, relRange } from "../lib/dates";
import { useListNav } from "../nav/useListNav";
import { usePane } from "../nav/Pane";
import { useOrigin } from "../nav/origin";
import { viewPathOf } from "../nav/views";
import { useSend } from "../lib/useSend";
import { Avatar } from "../components/Avatar";
import { Composer } from "../components/Composer";
import { ScheduledSends } from "../components/ScheduledSends";
import { ReactionModal } from "../components/ReactionDetails";
import { DayLine } from "../components/DayLine";
import { FeedPill } from "../components/FeedPill";
import { MessageBubble } from "../components/MessageBubble";
import { MediaViewerProvider } from "../components/MediaViewer";
import { Pill } from "../components/Pill";
import { TOOLBAR_BTN } from "../components/toolbarButton";
import { ThreadAsk } from "../components/ThreadAsk";
import { ThreadSummary } from "../components/ThreadSummary";
import { useSaveToggle } from "../lib/useSaved";
import { useSnooze } from "../lib/useSnooze";
import { useMute } from "../lib/useMute";
import { invalidateTriage } from "../lib/triage";
import { showUndoable } from "../lib/undo";
import { useArchivedView } from "../lib/usePersisted";

// One thread, full screen. Same reading surface as the conversation it was cut
// out of (the design port, stage 5): The same sticky header, the same
// bubbles, the same Open only lens. Landing here from a chat should feel like
// zooming in on part of the feed, not like arriving at a different app.
//
// Day separators and the first-of-a-run flag, which the conversation gets from
// buildFeed. Here there is only ever one thread, so it is just those two.
function withDays(messages: MessageOut[]) {
  let day = "";
  let last: string | null = null;
  return messages.map((m) => {
    const d = dayLabel(m.ts);
    const newDay = d !== day;
    if (newDay) {
      day = d;
      last = null;
    }
    const who = m.from_me ? "me" : m.sender ?? "?";
    const first = who !== last;
    last = who;
    return { m, day: newDay ? d : null, first };
  });
}

export default function ThreadViewPage() {
  const { id } = useParams();
  const threadId = Number(id);
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const origin = useOrigin();
  const qc = useQueryClient();
  const narrow = useMediaQuery("(max-width: 899px)") ?? false;
  // A resurfaced archived thread shows only messages since it was marked done.
  // Turning the lens off reveals the full history. Same app-global lens as the
  // lists and the conversation (useArchivedView), and the same Pill for it.
  const [showArchived, setShowArchived] = useArchivedView();
  // `?m=` rides into the fetch as `at`, so a deep link onto a message that has
  // since been marked done still has that message to land on.
  const at = params.get("m");
  const { data, isLoading } = useQuery({
    queryKey: ["thread", threadId, showArchived, at],
    queryFn: () => api.thread(threadId, showArchived, at ? Number(at) : null),
  });

  // `e` marks this whole thread done (read until a new message) and returns to
  // the list it came from. It navigates away (navigate(-1)) on success, so it
  // leaves the list behind and needs no triage race guard: Unlike the on-list
  // archive/snooze actions, which use useTriageMutation. Stays explicit.
  const refreshLists = () => invalidateTriage(qc);
  const archive = useMutation({
    mutationFn: () => api.archiveThread(threadId),
    // Drop this thread from the chat feed before we navigate back, so the feed
    // it returns to is already up to date.
    onMutate: () => dropThreadFromFeed(qc, threadId),
    // Same silent-failure guard as the chat archive (see Conversation.tsx).
    onError: (_e, _v, rollback) => {
      rollback?.();
      notifications.show({
        color: "red", message: "Couldn't mark done", autoClose: 2500 });
    },
    onSuccess: () => {
      showUndoable("Thread done", () =>
        api.unarchiveThread(threadId).then(refreshLists));
      navigate(-1);
    },
    onSettled: () => refreshLists(),
  });

  // Send: q/r/a compose to this thread's chat. Above the list it feeds into,
  // because the sends still waiting for WhatsApp are part of it.
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const send = useSend(
    data?.chat_id, ["thread", threadId, showArchived], `draft:thread:${threadId}`,
    composerRef);
  // Called bare below, not as `send.withPending(…)`: React Compiler would key
  // the list on all of `send`, which changes with every reply and reaction.
  const { withPending } = send;
  // Who `@` can offer in the composer. Groups only: In a 1:1 there is one other
  // person and singling them out says nothing the chat doesn't already.
  const chatId = data?.chat_id;
  const { data: mentionable } = useQuery({
    queryKey: ["chat-people", chatId],
    queryFn: () => api.chatPeople(chatId!),
    enabled: !!chatId?.includes("@g.us"),
    staleTime: 5 * 60_000,
  });
  // j/k move over the messages; `c` copies the focused message's text (no
  // sender/time). Messages don't drill in, so Enter opens media in the lightbox.
  //
  // My queued sends are merged in HERE, before anything reads the list: The nav
  // cursor, the day separators and the jump-to all count messages, and a bubble
  // the feed can see but the cursor can't is worse than no bubble.
  const messages = withPending(data?.messages ?? []);
  const names = useContactNames();

  // `m`: land on one message, centred and flashed. A search hit or deep link
  // into a chat now arrives HERE whenever its thread collapsed into a card in
  // the feed (Conversation.tsx), so this is the only place that message can be
  // pointed at. Once per id, after paint, same as the conversation's.
  const jumpTo = params.get("m");
  const jumped = useRef<string | null>(null);
  useEffect(() => {
    if (!jumpTo || messages.length === 0 || jumped.current === jumpTo) return;
    const el = document.getElementById(`msg-${jumpTo}`);
    if (!el) return;
    jumped.current = jumpTo;
    el.scrollIntoView({ block: "center" });
    el.animate(
      [{ background: "var(--ut-soft)" }, { background: "transparent" }],
      { duration: 1900, easing: "ease-out" },
    );
  }, [jumpTo, messages.length]);
  const { isSaved, toggle } = useSaveToggle();
  // `b` snoozes this whole thread until ~6am, then drops back to the list (where
  // it's now hidden), mirroring the done flow.
  const { snoozeThread } = useSnooze();
  const onSnoozePage = useCallback(() => {
    snoozeThread(threadId);
    navigate(-1);
  }, [snoozeThread, threadId, navigate]);
  // `m` mutes this thread for good and drops back to the list, mirroring the
  // done/snooze flows. Unmuting stays put: You reach it from the Muted view,
  // where navigating away would just bounce you off the list you came from.
  const { muteThread, unmuteThread } = useMute();
  const muted = data?.muted ?? false;
  const onMutePage = useCallback(() => {
    if (muted) { unmuteThread(threadId); return; }
    muteThread(threadId);
    navigate(-1);
  }, [muted, muteThread, unmuteThread, threadId, navigate]);
  // `f` files a complaint about how this thread was CUT: Two conversations in
  // one, or one split across several. Nothing on screen changes. It is raw
  // material for working on disentanglement (server.flag_thread).
  const [flagging, setFlagging] = useState(false);
  const openFlag = () => setFlagging(true);
  const flag = useMutation({
    mutationFn: (reason: string) => api.flagThread(threadId, reason),
    onSuccess: () => notifications.show({
      message: "Flagged for review", autoClose: 2000 }),
    onError: () => notifications.show({
      color: "red", message: "Couldn't flag", autoClose: 2500 }),
  });
  const toOf = () => null;  // messages don't drill in
  // Copy the resolved text (mentions as names), not the raw `@<id>`.
  const getCopyText = useCallback(
    (m: MessageOut) => resolveMentions(m.body, names), [names]);
  const [reactTarget, setReactTarget] = useState<MessageOut | null>(null);
  // Has this thread resurfaced from archive? Only then does the lens change what
  // THIS page shows. The Pill is rendered either way, because it is the app-wide
  // lens (same reasoning as the conversation). `a` composes here, so the lens is
  // on the Pill and on `o`: Never on `a`.
  const resurfaced = data?.archived_cutoff_ts != null;
  // Nothing left open here means the thread went done while you were reading it
  // - and the server then hands back the whole history instead, because a scope
  // with nothing open has no divider to draw (_archived_cutoff returns None).
  // That fallback is right when you deliberately open a done thread from All,
  // and exactly wrong here: The thread refills with everything just filed away.
  //
  // There is no per-message archive on this page, so the action was always in
  // the other pane and that list has already dropped the row. Land where marking
  // a whole chat done lands (the list's empty state) rather than on the chat,
  // which is now done itself and would only bounce us on.
  //
  // `archived` is the server's own predicate, so a thread emptied by SNOOZING
  // its last message counts too. Keyed on the thread the LOADED data belongs to,
  // so a thread opened while the previous one is still on screen can't be
  // credited with its open messages.
  const hadOpen = useRef<number | null>(null);
  const loaded = data?.thread_id;
  const open = !!data && !data.archived;
  const listPath = viewPathOf(origin);
  useEffect(() => {
    if (showArchived || loaded == null) return;
    if (open) { hadOpen.current = loaded; return; }
    if (hadOpen.current === loaded) {
      hadOpen.current = null;
      navigate(listPath);
    }
  }, [showArchived, loaded, open, navigate, listPath]);
  // Filled by the lightbox while it's mounted, so Enter can open the focused
  // message's photo/video (messages don't drill in, so Enter was a no-op).
  const openMedia = useRef<((msgId: number) => void) | null>(null);
  // Both ends of a long thread, the conversation's two pills one level in. A
  // thread arrives whole, so these are plain scrolls rather than the
  // conversation's paging walk, and each is shown only once its end is off
  // screen, so a short thread carries no chrome at all.
  const { scrollRef } = usePane();
  const [farUp, setFarUp] = useState(false);
  const [farDown, setFarDown] = useState(false);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const sync = () => {
      setFarUp(el.scrollHeight - el.scrollTop - el.clientHeight > 160);
      setFarDown(el.scrollTop > 160);
    };
    sync();
    el.addEventListener("scroll", sync, { passive: true });
    return () => el.removeEventListener("scroll", sync);
  }, [scrollRef, messages.length]);
  const { focusedIndex, focusEdge, navProps } = useListNav(messages, toOf, {
    storageKey: `thread:${threadId}`,
    chronological: true,
    skipOpenScroll: !!jumpTo,
    getCopyText,
    // Media, or the message's one link: The same rule the conversation uses.
    onOpen: (m: MessageOut) => {
      // A voice message plays where it sits: The lightbox has no audio page
      // (MediaViewer.kindOf), so Enter on one did nothing at all (feedback #1).
      if (toggleAudio(m.msg_id)) return;
      if (m.is_media) return void openMedia.current?.(m.msg_id);
      const url = soleLink(m.body);
      if (url) window.open(url, "_blank", "noreferrer");
    },
    onArchivePage: () => archive.mutate(),
    onSnoozePage,
    onMutePage,
    onFlagPage: openFlag,
    onToggleArchived: () => setShowArchived(!showArchived),
    onSave: (m: MessageOut) => toggle(m.msg_id, !isSaved(m)),
    onCompose: send.focusComposer,
    onReplyFocused: send.replyToMsg,
    onEditFocused: (m: MessageOut) => { if (canEdit(m)) send.editMsg(m); },
    onReactFocused: setReactTarget,
    // Up one level = wherever this was opened from, else this thread's chat
    // (Chats → Chat → Thread).
    upHref: origin
      ?? (data?.chat_id ? `/chats/${encodeURIComponent(data.chat_id)}` : "/chats"),
  });

  if (isLoading) return <Center mih={240}><Loader /></Center>;
  if (!data) return <Text>Thread not found.</Text>;

  const back = origin ?? `/chats/${encodeURIComponent(data.chat_id)}`;
  const backLabel = origin?.startsWith("/interests")
    ? "Back to Interests" : `Back to ${data.chat_name ?? "the chat"}`;
  // Summary first, the same order every card and inline thread uses. The two
  // disagreed, so 29% of threads were titled one way in the list and another
  // here (feedback #5). `label` survives as the fallback because it is written
  // at disentangle time and is the only title a thread has until the summary
  // pass reaches it.
  const title = data.summary ?? data.label ?? "Thread";
  const isGroup = data.chat_id.includes("@g.us");
  const rowActions: RowActions = {
    deleteSend: send.deleteSend,
    editMsg: send.editMsg,
    group: isGroup,
    isSaved,
    navProps,
    react: setReactTarget,
    replyToMsg: send.replyToMsg,
    retrySend: send.retrySend,
    toggleSave: toggle,
  };

  // The lens and the three thread actions. A thread has one control more than a
  // chat (mute), and at 375px that leaves the title about 130px: Enough to
  // render "React Compiler in prod" as "React…". So on a phone they get their
  // own row under the title rather than competing with it.
  const actions = (
    <>
      <Pill
        on={!showArchived}
        onClick={() => setShowArchived(!showArchived)}
        title={resurfaced
          ? "Off: this thread's pre-done history as well (the app-wide lens)"
          : "The app-wide lens: off shows what you have already dealt with"}
      >
        {narrow ? "Open" : "Open only"}
      </Pill>
      <Tooltip label="Snooze until ~6am (b)" openDelay={400}>
        <ActionIcon {...TOOLBAR_BTN} aria-label="Snooze thread" onClick={onSnoozePage}>
          <IconAlarmSnooze size={18} />
        </ActionIcon>
      </Tooltip>
      {/* Done ends at the next message. Mute doesn't end at all. */}
      <Tooltip
        label={muted ? "Unmute this thread (m)" : "Mute this thread (m)"}
        openDelay={400}
      >
        <ActionIcon
          {...TOOLBAR_BTN}
          // Filled rather than a tinted glyph: `default` gives every other
          // button the same frame, so the on-state has to be the whole button.
          variant={muted ? "filled" : "default"}
          color="brand"
          aria-label={muted ? "Unmute thread" : "Mute thread"}
          onClick={onMutePage}
        >
          {muted ? <IconBell size={18} /> : <IconBellOff size={18} />}
        </ActionIcon>
      </Tooltip>
      <Tooltip
        label={data.archived ? "Mark done again (e)" : "Mark thread done (e)"}
        openDelay={400}
      >
        <ActionIcon
          {...TOOLBAR_BTN} aria-label="Mark thread done"
          loading={archive.isPending}
          onClick={() => archive.mutate()}
        >
          <IconArchive size={18} />
        </ActionIcon>
      </Tooltip>
    </>
  );

  return (
    <MediaViewerProvider messages={messages} openRef={openMedia}>
      <div style={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
        {/* The conversation's header, one level in: The avatar is still the
            chat's, because that is what says where this thread came from. */}
        <div
          data-nav-inset="top"
          style={{
            background: "var(--ut-panel)",
            borderBottom: "1px solid var(--ut-line)",
            boxShadow: "var(--ut-shadow-s)",
            position: "sticky", top: 0, zIndex: 5,
          }}
        >
        <Group gap={12} wrap="nowrap" px="sm" py={8}>
          {/* Goes where Esc/u go, so the two never disagree. */}
          <Tooltip label={backLabel} openDelay={400}>
            <ActionIcon
              component={Link} to={back} {...TOOLBAR_BTN} aria-label={backLabel}
            >
              <IconArrowLeft size={18} />
            </ActionIcon>
          </Tooltip>
          <Avatar id={data.chat_id} name={data.chat_name ?? data.chat_id} size={38} />
          <div style={{ flex: 1, minWidth: 0 }}>
            <Group gap={6} wrap="nowrap">
              <Text fz={16} fw={700} lineClamp={1} style={{ letterSpacing: "-0.02em" }}>
                {title}
              </Text>
              {data.archived && <Badge size="xs" variant="light" color="gray">Done</Badge>}
              {data.muted && <Badge size="xs" variant="light" color="grape">Muted</Badge>}
            </Group>
            <Text fz={12} c="dimmed" lineClamp={1}>
              {data.n_msgs} message{data.n_msgs === 1 ? "" : "s"}
              {" · "}{relRange(data.start_ts, data.end_ts)}
              {data.chat_name && ` · ${data.chat_name}`}
            </Text>
          </div>
          {!narrow && actions}
        </Group>
        {narrow && (
          <Group gap={6} wrap="nowrap" justify="flex-end" px="sm" pb={8}>
            {actions}
          </Group>
        )}
        </div>

        {/* The conversation's own padding, uncapped: A thread is the same
            reading surface one level in, and a 620px column in the middle of a
            wide pane read as a different app rather than a zoom-in. */}
        <div style={{ flex: 1, padding: "12px 12px 4px" }}>
          {/* The recap, in the card the feed used to announce this thread with,
              so arriving here reads as a continuation of clicking it. Prefer the
              labeled version (Issue:/Conclusion:) over the one-line gist. */}
          {(data.summary_long || (data.summary && data.summary !== data.label)) && (
            <div
              style={{
                background: "var(--ut-soft)", borderRadius: "var(--mantine-radius-md)",
                boxShadow: "inset 0 0 0 1px var(--ut-mid)", color: "var(--ut-deep)",
                marginBottom: 8, padding: "8px 12px",
              }}
            >
              {data.summary_long
                ? <ThreadSummary text={data.summary_long} />
                : <Text fz="var(--ut-msg-fz)">{data.summary}</Text>}
              <ThreadAsk key={threadId} threadId={threadId} />
            </div>
          )}
          {resurfaced && !showArchived && (
            <Text size="xs" c="dimmed" mb={6} ta="center">
              Since you marked this thread done. Turn “Open only” off for the
              full history.
            </Text>
          )}

          <Rows
            act={rowActions} focusedIndex={focusedIndex} messages={messages}
            pendingReactions={send.pendingReactions}
          />

          {/* Not a triage action: It says the CUT is wrong, not that I'm done
              with it. Subtle, and at the end, because it is for the rare thread
              that reads as a mess, which you only know once you've read it. */}
          <Center mt="lg" mb="xs">
            <Tooltip label="Report this thread as badly cut (f)" openDelay={400}>
              <Button
                size="compact-xs" variant="subtle" color="gray"
                leftSection={<IconFlag size={13} />}
                onClick={openFlag}
              >
                Flag threading
              </Button>
            </Tooltip>
          </Center>
        </div>

        {/* The conversation's pills, one level in: The two ends of a long
            thread. Same row, same offset, so they land in the same place. */}
        <Group
          gap={6} wrap="nowrap" justify="flex-end"
          style={{
            position: "sticky", bottom: 76, alignSelf: "flex-end",
            marginRight: 16, zIndex: 6, pointerEvents: "none",
          }}
        >
          {farDown && (
            <FeedPill
              icon={<IconArrowUp size={14} />}
              onClick={() => focusEdge("first")}
            >
              Oldest
            </FeedPill>
          )}
          {farUp && (
            <FeedPill
              icon={<IconArrowDown size={14} />}
              onClick={() => focusEdge("last")}
            >
              Latest
            </FeedPill>
          )}
        </Group>

        <div
          data-nav-inset="bottom"
          style={{
            background: "var(--ut-panel)",
            borderTop: "1px solid var(--ut-line)",
            padding: "8px 12px",
            position: "sticky", bottom: 0, zIndex: 5,
          }}
        >
          <ScheduledSends chatId={data.chat_id} />
          <Composer
            ref={composerRef}
            chatName={data.chat_name}
            replyTo={send.replyTo}
            editing={send.editing}
            value={send.text}
            onChange={send.setText}
            onSend={send.send}
            // ⌘Enter: Reply, then mark the thread done and drop back to the list.
            onSendArchive={() => { send.send(); archive.mutate(); }}
            onSchedule={send.schedule}
            onClearReply={send.clearReply}
            onCancelEdit={send.cancelEdit}
            attachments={send.attachments}
            people={mentionable ?? []}
            onAttach={send.attachFromFiles}
            onClearAttachment={send.clearAttachment}
            busy={send.busy}
          />
        </div>
      </div>

      <ReactionModal
        target={reactTarget}
        pending={reactTarget ? send.pendingReactions[reactTarget.msg_id] : undefined}
        onClose={() => setReactTarget(null)}
        onToggle={send.toggleReaction}
        onPick={send.react}
      />
      <FlagThreadModal
        opened={flagging}
        onClose={() => setFlagging(false)}
        onSubmit={(reason) => flag.mutate(reason)}
      />
    </MediaViewerProvider>
  );
}

// What a row can do. One object, so the rows take it whole: The compiler keeps
// it while none of these change.
type RowActions = {
  deleteSend: (m: MessageOut) => void;
  editMsg: (m: MessageOut) => void;
  group: boolean;
  isSaved: (m: MessageOut) => boolean;
  navProps: (i: number) => { "data-nav-index": number; onClick: () => void };
  react: (m: MessageOut) => void;
  replyToMsg: (m: MessageOut) => void;
  retrySend: (m: MessageOut) => void;
  toggleSave: (msgId: number, next: boolean) => void;
};

// The messages, in their own component rather than a `rows.map` in the page:
// There React Compiler caches the list together with the header, which changes
// on every render, so each keystroke in the composer built all rows again.
function Rows({ act, focusedIndex, messages, pendingReactions }: {
  act: RowActions;
  focusedIndex: number;
  messages: MessageOut[];
  pendingReactions: Record<number, string>;
}) {
  return <>{withDays(messages).map(({ m, day, first }, i) => (
    <ThreadRow
      key={m.msg_id} act={act} day={day} first={first}
      focused={i === focusedIndex} i={i} m={m}
      pendingReaction={pendingReactions[m.msg_id]}
    />
  ))}</>;
}

// One message, in its own component so a j/k renders the two rows whose focus
// changed, not the whole thread. `memo`, because React Compiler caches what a
// component returns but not each element of a `.map`.
const ThreadRow = memo(function ThreadRow({
  act, day, first, focused, i, m, pendingReaction,
}: {
  act: RowActions;
  day: string | null;
  first: boolean;
  focused: boolean;
  i: number;
  m: MessageOut;
  pendingReaction?: string;
}) {
  return (
    <>
      {day && <DayLine label={day} />}
      <MessageBubble
        m={m}
        focused={focused}
        first={first}
        group={act.group}
        saved={act.isSaved(m)}
        onToggleSave={() => act.toggleSave(m.msg_id, !act.isSaved(m))}
        onReply={() => act.replyToMsg(m)}
        onReact={() => act.react(m)}
        onEdit={() => act.editMsg(m)}
        onReactWith={() => act.react(m)}
        onRetry={() => act.retrySend(m)}
        onDelete={() => act.deleteSend(m)}
        pendingReaction={pendingReaction}
        {...act.navProps(i)}
      />
    </>
  );
});

// What's wrong with this cut, in my own words. Required, unlike the interests
// thumbs-down: There the label is the datum and the sentence explains it, here
// the sentence IS the datum: A flag with nothing to read says only that some
// thread, somewhere, was off.
function FlagThreadModal({ opened, onClose, onSubmit }: {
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
    <Modal opened={opened} onClose={onClose} title="Flag threading" size="md" centered>
      <Stack>
        <Textarea
          label="What's wrong with this thread?"
          description="Which messages don't belong, or what got split apart. The messages on screen are recorded with it."
          placeholder="The last five messages are a different conversation, about the ski trip."
          autosize
          minRows={2}
          value={reason}
          onChange={(e) => setReason(e.currentTarget.value)}
          data-autofocus
        />
        <Group justify="flex-end">
          <Button variant="subtle" onClick={onClose}>Cancel</Button>
          <Button onClick={submit} disabled={!reason.trim()}>Flag</Button>
        </Group>
      </Stack>
    </Modal>
  );
}

import {
  useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject,
} from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { api, MessageOut, SendBody, SendMediaBody } from "../api/client";
import { absDateTime } from "./dates";
import { editMessages } from "./optimistic";
import { swapTrailing } from "./emoticons";
import { shrinkImage } from "./shrinkImage";
import { useDraft } from "./usePersisted";
import { useBridgeStatus } from "./useBridgeStatus";

// Shared send state + actions for a message view (thread or chat). Owns the
// composer text and reply target, the send mutation (text/reply) with an
// optimistic echo into the given query cache, and the reaction action (q), which
// shows a placeholder pill until the real reaction comes back.
//
// The send only ENQUEUES. The real row lands after the bridge round-trip (send,
// then re-ingest, ~5-10s later). The optimistic bubble bridges that gap and is
// replaced by the real (reactable) row when the server's SSE bump triggers a
// refetch: See lib/useLiveEvents.ts. So there's no polling here. See docs/wa-send.md.
//
// The bubble is HELD IN STATE and merged in at render (`withPending`), not
// written into the query cache. A cache edit is wiped by the very next refetch,
// and a refetch is exactly what the FIRST message landing triggers: The second
// message you typed blinked out and came back five seconds later, when its own
// row arrived (feedback #4, 2026-08-28). Same reasoning as pendingReactions
// below, and the same shape.
//
// `queryKey` must point at a cache holding messages: One page or several, see
// editMessages. `draftKey` names the VIEW. It scopes the unsent draft and the
// pending bubbles both: The chat id for a chat, the thread id for a thread, so
// neither a draft nor a queued send typed while reading one thread turns up in
// its sibling. Not derived from `queryKey`, which carries view state
// (showArchived) and would drop the draft when you toggle it.

// The reaction I've just sent that hasn't come back yet: msg_id → emoji, or ""
// while I'm taking mine off. One per message, because WhatsApp allows one
// reaction per person: Reacting again MOVES mine rather than adding a second.
//
// Held as React state and merged in at render (see reactionsOf) rather than
// written into the query cache like the send echo, because a live SSE bump
// refetches these messages mid-flight: An optimistic cache edit would be wiped by
// an unrelated incoming message and the pill would blink out.
type PendingReactions = Record<number, string>;

// One queued send, tagged with the view it was fired from (`draftKey`: The chat
// id in a chat, the thread id in a thread). Tagged because this hook's state
// OUTLIVES the chat it belongs to: The router maps every /chats/:chatId to one
// ConversationPage element, so switching chats changes the param without
// remounting anything here. Untagged, a send fired just before the switch drew
// its bubble in the NEXT chat, where it did not belong, and sat there until the
// 120s sweep took it (2026-08-31).
//
// Tagged rather than cleared on the switch, because the send really is still in
// flight: Coming back inside the round-trip should still show it waiting.
//
// `waId` is the WhatsApp id the send will carry, and so the stanza_id of the row
// that replaces the bubble. Unset for the moment its hash is computing.
//
// `req` is the request itself, kept for Retry: The same action_id again, so a
// first try that did reach the server is not queued twice (enqueue_send).
// `queued` once the server took it. Until then a text send is also in
// localStorage, so a failed one outlives a reload (feedback "A 503 lost my
// message"). A picture is not: Its File cannot be stored.
type PendingSend = {
  view: string; msg: MessageOut; req: SendRequest; queued?: boolean; waId?: string;
};
type SendRequest =
  { chatId: string; text: SendBody } | { chatId: string; media: SendMediaBody };
// What one view keeps in localStorage: Its text sends the server never took.
type StoredSend = { msg: MessageOut; req: { chatId: string; text: SendBody } };
const unsentKey = (view: string) => `unsent:${view}`;

function readUnsent(view: string): StoredSend[] {
  try {
    return JSON.parse(localStorage.getItem(unsentKey(view)) ?? "[]");
  } catch {
    return [];
  }
}

function writeUnsent(view: string, ps: PendingSend[]): void {
  const keep: StoredSend[] = [];
  for (const p of ps) {
    if (p.view === view && !p.queued && "text" in p.req) {
      keep.push({ msg: p.msg, req: p.req });
    }
  }
  try {
    if (keep.length) localStorage.setItem(unsentKey(view), JSON.stringify(keep));
    else localStorage.removeItem(unsentKey(view));
  } catch {
    /* ignore */
  }
}

// How long a placeholder reaction waits for its real counterpart. Generous next
// to the ~5-10s round-trip: A pill that lingers a moment reads far better than
// one that disappears just before the real one arrives.
const PENDING_REACTION_MS = 30_000;

// One pasted picture, waiting to be sent. `url` is an object URL for the
// thumbnail, revoked when the attachment is dropped, or once the bubble that
// shows it has been replaced by the real row: A blob left unrevoked pins its
// bytes in memory for the life of the tab.
export type Attachment = { file: File; url: string };

// How many pictures one message can carry. WhatsApp has no album on this road,
// so each goes as its own message and the caption rides on the first (feedback
// #6, 2026-08-29). The cap is against a dropped folder, not against intent: Ten
// sends is already more than anyone means to fire off in one keystroke.
const MAX_ATTACHMENTS = 10;

// How long an optimistic bubble waits for its real counterpart before giving up
// and removing itself. Generous next to the ~5-10s round-trip: The send has
// been accepted by the server, so the row is coming, and a bubble that vanishes
// a moment early is the very flicker this exists to stop.
const PENDING_SEND_MS = 120_000;

// Unique per bubble, and far below any real msg_id: The wa-web placeholders are
// negative too, but they sit in the low thousands. A counter rather than
// `-Date.now()` on its own, because sending three pictures mints three ids
// inside the same millisecond. Counting UP, because the chat feed breaks a tie
// on `ts` by msg_id: Counting down showed two sends of the same second in
// reverse. Scaled so that ids kept in localStorage from an earlier page load
// stay distinct from this one's.
let nextEchoId = -Date.now() * 1000;
// A function, not `nextEchoId++` inline: React Compiler skips a hook that
// updates a module variable in its own body.
const mintEchoId = () => nextEchoId++;

/** The WhatsApp id the bridge sends `actionId` under (bridge/send.go
 *  derivedMsgID, pinned by its test). A match on what I typed used to stand in
 *  for it, and the same short text sent twice inside two minutes then took the
 *  second bubble down at once, settled by the first one's row. */
async function waIdOf(actionId: string): Promise<string> {
  const data = new TextEncoder().encode(`ut-send:${actionId}`);
  const sum = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(sum.slice(0, 16), (b) => b.toString(16).padStart(2, "0"))
    .join("").toUpperCase();
}

// What the composer will take off the clipboard. Matches the server's whitelist
// (send_outbox.IMAGE_MIMES): A paste it accepts here and the server refuses is a
// thumbnail that sits there and then fails on send.
const PASTE_MIMES = ["image/jpeg", "image/png", "image/webp", "image/gif"];

// `composerRef` comes from the page, not from here: React Compiler reads any
// value off an object that holds a ref as a ref read, so a ref in the returned
// object would make the page skip memoization.
export function useSend(
  chatId: string | undefined, queryKey: readonly unknown[], draftKey: string | null,
  composerRef: RefObject<HTMLTextAreaElement | null>,
) {
  const qc = useQueryClient();
  const [text, setText] = useDraft(draftKey);
  const [replyTo, setReplyTo] = useState<MessageOut | null>(null);
  const [editing, setEditing] = useState<MessageOut | null>(null);
  const [pendingReactions, setPendingReactions] = useState<PendingReactions>({});
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  // The bubbles for sends that are queued but not yet back from WhatsApp.
  const [pending, setPending] = useState<PendingSend[]>([]);
  // Each bubble's give-up timer. A failed bubble has none: It waits for me.
  const expiry = useRef(new Map<number, ReturnType<typeof setTimeout>>());
  // The views whose stored sends are loaded into `pending`, and so written back.
  const loaded = useRef(new Set<string>());
  // The half-written message editing borrowed the box from. Editing loads the
  // old text over whatever is in there, and a draft you were part-way through is
  // not something a misclick should be allowed to eat.
  const stashedDraft = useRef("");
  // The latest draft and edit target, for editMsg to read when it runs. Refs, so
  // editMsg stays the same function while you type: It is in every feed row's
  // props, and a new one would render every row again on each key. Kept in a
  // layout effect: React Compiler skips a hook that writes a ref in render.
  const textRef = useRef(text);
  const editingRef = useRef(editing);
  // The same for retrySend, which reads the request a bubble holds.
  const pendingRef = useRef(pending);
  useLayoutEffect(() => {
    textRef.current = text;
    editingRef.current = editing;
    pendingRef.current = pending;
  });
  const { reason: offline } = useBridgeStatus();
  // Said at send time, so a message typed during an outage is not mistaken for
  // sent. The server keeps it queued, and the bridge sends it once back.
  const warnOffline = () => notifications.show({
    id: "send-offline", color: "red", title: "Not sent yet",
    message: offline === "server"
      ? "Unthread's server can't be reached."
      : "WhatsApp is disconnected. It goes out once the connection is back.",
  });

  // Above the effect below, which calls noteWaId: React Compiler skips a hook
  // that uses a function before declaring it.
  const patchPending = (msgId: number, patch: (p: PendingSend) => PendingSend) =>
    setPending((ps) => ps.map((p) => (p.msg.msg_id === msgId ? patch(p) : p)));

  // Lands long before the ~5-10s round-trip does.
  const noteWaId = (msgId: number, actionId: string) =>
    void waIdOf(actionId).then((waId) => patchPending(msgId, (p) => ({ ...p, waId })));

  // Above the load in the effect below, so on a view's first render it runs
  // before that view is loaded, and cannot write its stored sends away.
  useEffect(() => {
    for (const view of loaded.current) writeUnsent(view, pending);
  }, [pending]);

  // Leaving the view empties the composer's aim. All of this belongs to ONE view
  // and this hook's state OUTLIVES it: The router maps every /chats/:chatId to
  // one ConversationPage element, so switching chats changes the param and
  // remounts nothing. Without this the reply strip, a half-finished edit and any
  // pasted pictures stayed loaded after the switch, every one of them pointing
  // at a message in the chat you just left, and sending then quoted or edited
  // across chats. (`pending` is the exception: A queued send is genuinely still
  // in flight, so it is tagged per view instead. See PendingSend.)
  //
  // An effect rather than the reset-during-render that usePersisted.useDraft
  // uses, because dropping the pictures has to revoke their object URLs: React
  // may discard a render, which would take the state reset with it and leave the
  // thumbnails showing revoked blobs. The cost is one frame of the old strip,
  // invisible against a whole view swapping out.
  useEffect(() => {
    setReplyTo(null);
    setEditing(null);
    stashedDraft.current = "";
    setAttachments((prev) => {
      for (const a of prev) URL.revokeObjectURL(a.url);
      return prev.length ? [] : prev;
    });
    // The sends a reload or a closed tab left unsent. Nothing is in flight for
    // them any more, so they come back failed, for Retry or Delete.
    if (!draftKey || loaded.current.has(draftKey)) return;
    loaded.current.add(draftKey);
    const stored = readUnsent(draftKey);
    if (!stored.length) return;
    setPending((ps) => [
      ...stored.map(({ msg, req }) => (
        { view: draftKey, msg: { ...msg, status: "failed" as const }, req })),
      ...ps,
    ]);
    for (const { msg, req } of stored) noteWaId(msg.msg_id, req.text.action_id);
  }, [draftKey]);

  // focusComposer and replyToMsg keep a stable identity: They land in
  // useListNav's `onCompose` / `onReplyFocused`, which are register-effect deps
  // (see nav/useListNav). The rest is the compiler's.
  const focusComposer = useCallback(() => composerRef.current?.focus(), [composerRef]);

  /** Take every image off a paste or a drop and ADD it to what is already
   *  waiting. Returns whether it took any, so the caller knows whether to
   *  swallow the event.
   *
   *  Adding rather than replacing is the whole of feedback #6: Pasting a second
   *  screenshot used to look like the paste had failed, because the first
   *  thumbnail was simply swapped for the second. */
  const attachFromFiles = (files: FileList | File[] | null): boolean => {
    const imgs = [...(files ?? [])].filter((f) => PASTE_MIMES.includes(f.type));
    if (!imgs.length) return false;
    setAttachments((prev) => [
      ...prev,
      ...imgs.slice(0, Math.max(0, MAX_ATTACHMENTS - prev.length))
        .map((file) => ({ file, url: URL.createObjectURL(file) })),
    ]);
    return true;
  };

  /** Drop one waiting picture, or (with no index) every one of them. */
  const clearAttachment = (index?: number) => {
    setAttachments((prev) => {
      const gone = index == null ? prev : prev.filter((_, i) => i === index);
      for (const a of gone) URL.revokeObjectURL(a.url);
      return index == null ? [] : prev.filter((_, i) => i !== index);
    });
  };
  const clearReply = () => setReplyTo(null);
  const replyToMsg = useCallback((m: MessageOut) => {
    setReplyTo(m);
    focusComposer();
  }, [focusComposer]);

  // Editing happens IN the composer rather than inside the bubble: It is the one
  // box that already autosizes, handles Enter/Alt+Enter, and raises a phone
  // keyboard without fighting the feed's scroll. WhatsApp Web does the same.
  const editMsg = (m: MessageOut) => {
    // Stash HERE, not inside a setEditing updater: React runs an updater during
    // the next render, by which time setText below has already replaced the
    // draft, so the "old" text it saved was the message's own, and cancelling
    // put the edit back instead of the draft.
    if (!editingRef.current) stashedDraft.current = textRef.current;
    setEditing(m);
    setReplyTo(null);
    setText(m.body ?? "");
    focusComposer();
  };

  const cancelEdit = () => {
    setEditing(null);
    setText(stashedDraft.current);
    stashedDraft.current = "";
  };

  // Edits, reactions and schedules only. A message that fails to queue says so
  // on its own bubble instead.
  const failed = (e: unknown) =>
    notifications.show({ color: "red", message: `Couldn't queue: ${e}` });

  const mutation = useMutation({
    mutationFn: (body: SendBody) => api.send(chatId!, body),
    onError: failed,
  });
  // The messages, apart from the mutation above so a failure has no toast. One
  // for text, one for pictures, which go as multipart. `busy` reads all three
  // so the send button is disabled either way. Called through mutateAsync: Its
  // promise settles for every call, where the callbacks passed to mutate fire
  // for the last one only, and a batch of pictures is several calls.
  const textMutation = useMutation({
    mutationFn: ({ chatId, body }: { chatId: string; body: SendBody }) =>
      api.send(chatId, body),
  });
  const mediaMutation = useMutation({
    mutationFn: async ({ chatId, body }: { chatId: string; body: SendMediaBody }) =>
      api.sendMedia(chatId, { ...body, file: await shrinkImage(body.file) }),
  });
  // Destructured, so the functions that call them do not change with every
  // render of the mutation objects (see the react-compiler-traps note).
  const { mutateAsync: enqueueText } = textMutation;
  const { mutateAsync: enqueueMedia } = mediaMutation;

  // Sending an edit is a different shape entirely: Nothing new appears, an
  // existing bubble changes. So the optimistic step rewrites that message in
  // place, and rolls the old text back if the enqueue is refused (the server
  // turns down an edit that is too late, or not mine: See enqueue_send).
  const sendEdit = () => {
    const target = editing;
    const body = swapTrailing(text.trim());
    if (!target || !body || !chatId) return;
    const was = target.body;
    const rewrite = (to: string | null) => editMessages(qc, queryKey, (ms) =>
      ms.map((m) => (m.msg_id === target.msg_id ? { ...m, body: to } : m)));
    rewrite(body);
    mutation.mutate(
      {
        action_id: crypto.randomUUID(), kind: "edit", text: body,
        target_msg_id: target.msg_id,
      },
      { onError: () => rewrite(was) },
    );
    setEditing(null);
    setText(stashedDraft.current);
    stashedDraft.current = "";
    notifications.show({ message: "Edit queued", autoClose: 1500 });
  };

  /** Take one bubble back: The real row arrived, I deleted it, or it waited
   *  long enough. Its blob goes with it, which is also the only place a
   *  sent picture's object URL is ever revoked. */
  const dropPending = (msgId: number) => {
    clearTimeout(expiry.current.get(msgId));
    expiry.current.delete(msgId);
    setPending((ps) => {
      const gone = ps.find((p) => p.msg.msg_id === msgId);
      if (!gone) return ps;
      if (gone.msg.local_url) URL.revokeObjectURL(gone.msg.local_url);
      return ps.filter((p) => p !== gone);
    });
  };

  /** Post one bubble's request, and wait for its real row. A refused or lost
   *  request turns the bubble red rather than taking it away: It holds the only
   *  copy of what I typed. */
  const enqueue = (msgId: number, req: SendRequest) => {
    const posted = "text" in req
      ? enqueueText({ chatId: req.chatId, body: req.text })
      : enqueueMedia({ chatId: req.chatId, body: req.media });
    posted.then(
      () => patchPending(msgId, (p) => ({ ...p, queued: true })),
      (e: unknown) => {
        clearTimeout(expiry.current.get(msgId));
        expiry.current.delete(msgId);
        // fetch throws a TypeError when the server can't be reached. Its text
        // ("Failed to fetch") explains nothing.
        const send_error =
          e instanceof Error && !(e instanceof TypeError) ? e.message : undefined;
        patchPending(msgId, (p) => (
          { ...p, msg: { ...p.msg, status: "failed", send_error } }));
      },
    );
    // Stop waiting eventually. The real row usually lands well inside this and
    // takes the bubble down on its own. The warning asks the queue, not the
    // bubble: A bubble also outlives a good send when I switch chats (#28).
    // A send still pending needs no toast: HeldSends asks about it at 3 minutes.
    // A failed status request says nothing about the send, so it stays quiet
    // too (#31: It read as "Not sent yet" after every send that went out).
    const actionId = "text" in req ? req.text.action_id : req.media.action_id;
    expiry.current.set(msgId, setTimeout(async () => {
      dropPending(msgId);
      const res = await api.sendStatus(actionId).catch(() => null);
      if (res?.status !== "gave_up") return;
      const what = ("text" in req ? req.text.text : req.media.caption) || "Photo";
      notifications.show({
        color: "red", title: "Not sent",
        message: `WhatsApp refused "${what.slice(0, 60)}" several times. Send it again.`,
        autoClose: false,
      });
    }, PENDING_SEND_MS));
  };

  /** Post a failed bubble's request again, under the same action_id. */
  const retrySend = (m: MessageOut) => {
    const p = pendingRef.current.find((q) => q.msg.msg_id === m.msg_id);
    if (p?.msg.status !== "failed") return;
    patchPending(m.msg_id, (q) => ({ ...q, msg: { ...q.msg, status: "pending" } }));
    enqueue(m.msg_id, p.req);
    if (offline) warnOffline();
  };

  /** Give up on a failed bubble, and on what it held. */
  const deleteSend = (m: MessageOut) => dropPending(m.msg_id);

  // The bubbles this render found a real row for. Filled by withPending below,
  // emptied by the effect.
  const settled = useRef<number[]>([]);

  // A replaced bubble comes out of STATE, not just out of the render. It used to
  // stay for the whole PENDING_SEND_MS and was merely hidden each render by a
  // match that then went by the BODY. So any rewrite of that body broke the
  // match and brought the bubble back, holding the text I had typed: Fixing a
  // typo in the message I had just sent showed it twice until a page reload
  // (feedback #12). Editing it on the phone did the same, since that re-ingest
  // rewrites the same row.
  useEffect(() => {
    if (!settled.current.length) return;
    const ids = settled.current;
    settled.current = [];
    for (const id of ids) dropPending(id);
  });

  /** The view's messages with my un-landed sends appended, in the order I sent
   *  them. A bubble drops out the moment the server's list holds the row it was
   *  standing in for, so the swap happens inside one render and nothing blinks.
   *
   *  Returns `ms` itself when nothing is waiting, so a view that never sends
   *  re-renders no more than it did before. */
  const withPending = (ms: MessageOut[]): MessageOut[] => {
    // Only this view's own sends: The rest belong to a chat this same component
    // instance was showing a moment ago. See PendingSend.
    const mine = pending.filter((p) => p.view === draftKey);
    if (!mine.length) return ms;
    const landed = new Set(ms.map((m) => m.stanza_id));
    const open = mine.filter((p) => {
      const hit = p.waId !== undefined && landed.has(p.waId);
      if (hit) settled.current.push(p.msg.msg_id);
      return !hit;
    });
    return open.length ? [...ms, ...open.map((p) => p.msg)] : ms;
  };

  const send = () => {
    if (editing) return sendEdit();
    // A message ending in an emoticon never gets the space that would have
    // swapped it while typing, and the end is where one usually sits.
    const body = swapTrailing(text.trim());
    const pictures = attachments;
    // A picture on its own is a message. Text on its own is a message. Neither
    // is not.
    if ((!body && !pictures.length) || !chatId || !draftKey) return;
    // Read once: The bubbles below are tagged with the view as it is NOW, not as
    // it will be by the time the round-trip lands.
    const view = draftKey;
    const target = replyTo;
    const targetId = target?.reactable ? target.msg_id : undefined;
    // One id per batch, with the position appended. The bridge drains the queue
    // by (created_at, action_id), and a batch of pictures all lands in the same
    // second: Without a suffix that sorts, three pasted photos go out in
    // whatever order their random UUIDs happened to fall in. Zero-padded so ten
    // of them still sort as ten, not as 1, 10, 2.
    const batch = crypto.randomUUID();
    const actionId = (i: number) => `${batch}-${String(i).padStart(2, "0")}`;

    // The bubble to show until the real row lands. `picture` also decides
    // whether this is a media message at all, and `quote` is the reply strip,
    // which only the first of a batch carries.
    const echo = (
      caption: string, picture: Attachment | null, quote: MessageOut | null,
    ): MessageOut => ({
      msg_id: mintEchoId(), chat_id: chatId, chat_name: null, sender: null,
      // No thread until a disentanglement run puts it in one, so it lands in the
      // feed unthreaded, which is honest: Nothing has cut it yet.
      thread_id: null,
      from_me: true, ts: Math.floor(Date.now() / 1000),
      // For a picture the text is its CAPTION, which is where a media bubble
      // already puts `body`, so the same field, and an empty one stays null
      // rather than rendering an empty line under the image.
      body: caption || null,
      is_media: !!picture,
      mime: picture?.file.type ?? null,
      media_kind: picture ? "image" : null,
      media_removed: false,
      media_pending: false, media_missing: false,
      // The bytes are in this browser and nowhere else yet: The server has no
      // row to serve them from until the bridge has sent the picture and put a
      // copy back (see lib/media.mediaSrc).
      local_url: picture?.url,
      archived: false, saved: false, is_status: false, reactable: false, reactions: [],
      // Queued, not yet on the wire: The clock tick. The real row replaces this
      // bubble once the bridge round-trip lands, and its ticks take over.
      status: "pending", delivered_count: 0, read_count: 0, n_recipients: 0,
      reply_to_id: quote?.reactable ? quote.msg_id : null,
      reply_sender: quote?.sender ?? null,
      reply_from_me: quote?.from_me ?? null,
      reply_body: quote?.body ?? null,
      reply_is_media: quote?.is_media ?? false,
    });

    // Each picture is its own message, because this road has no album: The
    // caption rides on the FIRST, exactly as WhatsApp captions an album, and so
    // does the reply target, since a quote answers one message once.
    const sendPicture = (picture: Attachment, i: number): PendingSend => {
      const first = i === 0;
      return {
        view, msg: echo(first ? body : "", picture, first ? target : null),
        req: {
          chatId, media: {
            action_id: actionId(i), file: picture.file,
            caption: first ? body : "",
            target_msg_id: first ? targetId : undefined,
          },
        },
      };
    };
    const sendText = (): PendingSend => ({
      view, msg: echo(body, null, target),
      req: {
        chatId, text: {
          action_id: actionId(0), kind: target ? "reply" : "text", text: body,
          target_msg_id: target?.msg_id,
        },
      },
    });
    const bubbles = pictures.length ? pictures.map(sendPicture) : [sendText()];

    setPending((ps) => [...ps, ...bubbles]);
    // bubbles[i] goes as actionId(i).
    bubbles.forEach((p, i) => {
      noteWaId(p.msg.msg_id, actionId(i));
      enqueue(p.msg.msg_id, p.req);
    });
    // Clear the strip WITHOUT revoking: The bubbles are showing those same blobs
    // until the real rows replace them, and revoking now blanks what you sent.
    setAttachments([]);
    setText("");
    setReplyTo(null);
    // No "Queued" toast when online: The bubble's clock already says it (#34).
    if (offline) warnOffline();
  };

  // Send later. No bubble: Nothing is on its way yet, and one would sit there
  // for hours. The chat's Scheduled strip shows it instead (ScheduledSends).
  // Messages only, as the server allows: No pictures, no edit.
  const schedule = (at: Date) => {
    const body = swapTrailing(text.trim());
    if (!body || !chatId || editing || attachments.length) return;
    const target = replyTo;
    const sendAt = Math.floor(at.getTime() / 1000);
    mutation.mutate(
      {
        action_id: crypto.randomUUID(), kind: target ? "reply" : "text",
        text: body, target_msg_id: target?.msg_id, send_at: sendAt,
      },
      {
        onSuccess: () => {
          void qc.invalidateQueries({ queryKey: ["scheduled", chatId] });
          notifications.show({
            message: `Scheduled for ${absDateTime(sendAt)}`, autoClose: 2500,
          });
        },
        // Refused (a time too soon, say): Put the text back to fix and retry.
        onError: () => { setText(body); setReplyTo(target); },
      },
    );
    setText("");
    setReplyTo(null);
  };

  // `emoji` is what my reaction on this message becomes: "" takes it off.
  const react = (m: MessageOut, emoji: string) => {
    if (!chatId) return;
    if (!m.reactable) {
      notifications.show({ color: "yellow", message: "Can't react to this message" });
      return;
    }
    const drop = () => setPendingReactions((p) => {
      // Only if it's still THIS change in flight: a second click has its own
      // placeholder, and clearing that one would take the newer pill away.
      if (p[m.msg_id] !== emoji) return p;
      const next = { ...p };
      delete next[m.msg_id];
      return next;
    });
    setPendingReactions((p) => ({ ...p, [m.msg_id]: emoji }));
    if (offline) warnOffline();
    mutation.mutate(
      {
        action_id: crypto.randomUUID(), kind: "react", text: emoji,
        target_msg_id: m.msg_id,
      },
      { onError: drop },  // enqueue failed: Take the pill back
    );
    // Stop waiting eventually. The real reaction usually lands well inside this
    // and hides the placeholder on its own, so in practice this only clears a
    // reaction that was queued but never came back.
    setTimeout(drop, PENDING_REACTION_MS);
  };

  // Clicking a pill. One reaction per person, so picking the one I already hold
  // means taking it off, and picking any other means moving it.
  //
  // What I hold is what I last SENT, if I've sent anything this session: the
  // server is still a bridge round-trip behind, so reading `mine` off it alone
  // meant a second click on the pill I had just added re-sent the same emoji
  // instead of clearing it: The one case where clicking twice is obviously
  // "undo". Reactions imported from a phone backup carry no reactor at all
  // (repair_stanza_ids.import_reactions), so for those `mine` is false and a
  // click can only ever set; nothing here can recover what the source didn't
  // record.
  const toggleReaction = (m: MessageOut, emoji: string) => {
    const pending = pendingReactions[m.msg_id];
    const held = pending !== undefined
      ? pending
      : (m.reactions ?? []).find((r) => r.mine)?.emoji ?? "";
    react(m, held === emoji ? "" : emoji);
  };

  return {
    text, setText, replyTo, clearReply, replyToMsg, focusComposer, send, schedule,
    react,
    toggleReaction, pendingReactions, editing, editMsg, cancelEdit,
    attachments, attachFromFiles, clearAttachment, withPending, retrySend,
    deleteSend,
    busy: mutation.isPending || textMutation.isPending || mediaMutation.isPending,
  };
}

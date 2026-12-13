import {
  Anchor, ActionIcon, Box, Center, Collapse, Group, Image, List, Stack, Text,
  Tooltip,
} from "@mantine/core";
import {
  IconAlertCircleFilled, IconArchive, IconArchiveOff, IconArrowBackUp, IconBookmark,
  IconBookmarkFilled,
  IconCheck, IconChecks, IconClock, IconDeviceMobile, IconMoodSmile,
  IconChevronDown, IconChevronRight,
  IconPaperclip, IconPencil, IconPhotoOff, IconPlayerPlayFilled, IconTrash,
} from "@tabler/icons-react";
import { useState } from "react";
import { canEdit, MessageOut, ReactionActor } from "../api/client";
import { useText } from "../lib/contacts";
import { mediaSrc, mediaState } from "../lib/media";
import { useMediaViewer } from "./MediaViewer";

// The parts of a message that don't depend on how it's framed: its quote, its
// media, its ticks, its reaction pills. Two frames use them: MessageCard (the
// thread, Saved and interest views) and MessageBubble (the conversation feed),
// and neither should own the rules for what a purged attachment says.

// The size of message text, the same token the bubble and the composer use
// (styles.css --ut-msg-fz: 14.5px, 16px on a touch screen). A voice transcript
// IS the message, so it reads at the size the rest of the feed reads at, not at
// the caption size it used to borrow (app feedback #11).
const MSG_FZ = "var(--ut-msg-fz)";

// What to call an attachment we can't show. media_kind is our own noun for it
// (classify.py) and the only hint we have for media whose bytes never reached
// us: Those rows carry no mime.
const MEDIA_NOUNS: Record<string, string> = {
  audio: "Voice message", contact: "Contact card", document: "Document",
  image: "Photo", sticker: "Sticker", video: "Video",
};

// Stands in for media we can't render, whatever the reason.
function MediaPlaceholder({ icon, children }: { icon: React.ReactNode; children: string }) {
  return (
    <Group
      gap={6}
      c="dimmed"
      p="xs"
      style={{
        background: "var(--mantine-color-default-hover)",
        borderRadius: "var(--mantine-radius-md)",
      }}
    >
      {icon}
      <Text size="sm" fs="italic">{children}</Text>
    </Group>
  );
}

// What the ticks are claiming, spelled out. In a group WhatsApp only upgrades
// them once everyone has acked, so a partially-delivered message reads as "sent",
// the tooltip is where the useful detail goes.
function tickLabel(m: MessageOut): string {
  const group = m.n_recipients > 1;
  switch (m.status) {
    case "pending": return "Sending…";
    case "failed": return "Not sent";
    case "read": return group ? `Read by all ${m.n_recipients}` : "Read";
    case "delivered":
      return group ? `Delivered to all ${m.n_recipients}` : "Delivered";
    default:
      return group && m.delivered_count > 0
        ? `Sent · delivered to ${m.delivered_count} of ${m.n_recipients}`
        : "Sent";
  }
}

// How far the bubble's own footer row is faded (MessageBubble). The ticks carry
// it themselves rather than inheriting it from the row, because CSS opacity
// multiplies down and a row-level fade would cap the read blue too.
const BUBBLE_DIM = 0.72;

// WhatsApp's outbound ticks. Renders nothing without a status: Receipts only
// exist for messages the bridge was live for, and a grey check on everything
// older would assert it was never delivered (see server._tick_status).
export function Ticks({ m, on }: { m: MessageOut; on?: "bubble" }) {
  if (!m.from_me || !m.status) return null;
  const read = m.status === "read";
  const failed = m.status === "failed";
  const bubble = on === "bubble";
  const Icon = m.status === "pending" ? IconClock
    : failed ? IconAlertCircleFilled
    : m.status === "sent" ? IconCheck : IconChecks;
  return (
    <Tooltip label={tickLabel(m)} openDelay={400}>
      {/* Read is the one state with a colour of its own, and it needs one on
          BOTH grounds. On a filled bubble the ticks used to inherit the bubble
          and lean on opacity, which left "read" drawing the same white ✓✓ as
          "delivered". The state you actually look for was the one the feed
          couldn't say. The other states stay as quiet as the time beside them,
          since on that ground there is no "dimmed" that reads. */}
      <Text
        span
        c={failed ? "red"
          : read ? (bubble ? "var(--ut-read-on-accent)" : "var(--ut-read)")
          : bubble ? undefined : "dimmed"}
        lh={0}
        style={{ opacity: bubble && !read && !failed ? BUBBLE_DIM : undefined }}
        aria-label={tickLabel(m)}
      >
        <Icon size={bubble ? 13 : 15} />
      </Text>
    </Tooltip>
  );
}

/** The quoted message a reply is answering. Clicking it jumps to the parent when
 *  the parent is on screen (same DOM), which is why the ids are global. */
export function QuoteBlock({ m, tint }: { m: MessageOut; tint?: string }) {
  const T = useText();
  const jump = (e: React.MouseEvent) => {
    if (m.reply_to_id == null) return;
    // Don't let the click bubble to the card / list-nav cursor, which would
    // scroll right back to the clicked message.
    e.preventDefault();
    e.stopPropagation();
    const el = document.getElementById(`msg-${m.reply_to_id}`);
    if (!el) return;
    // Instant jump (smooth is unusably slow across a long list) + a short
    // highlight pulse so the eye lands on the right message.
    el.scrollIntoView({ block: "center" });
    el.animate(
      [{ boxShadow: "0 0 0 3px var(--ut-accent)" }, { boxShadow: "none" }],
      { duration: 1200, easing: "ease-out" },
    );
  };
  return (
    <Box
      onClick={jump}
      mb={6}
      p="6px 12px"
      style={{
        borderLeft: tint ? undefined : "3px solid var(--ut-accent)",
        borderRadius: "var(--mantine-radius-sm)",
        background: tint ?? "var(--mantine-color-default-hover)",
        cursor: m.reply_to_id != null ? "pointer" : undefined,
      }}
    >
      <Text size="xs" fw={700} c={tint ? undefined : "brand"}>
        {m.reply_from_me ? "You" : T.name(m.reply_sender) || "Quoted"}
      </Text>
      <Text size="xs" lineClamp={2} opacity={0.72} style={{ whiteSpace: "pre-wrap" }}>
        {T.rich(m.reply_body) ||
          (m.reply_is_media ? <Text span fs="italic" inherit>media</Text> : "…")}
      </Text>
    </Box>
  );
}

/** A message's attachment: The picture/video/player/link, or the placeholder
 *  that says why there is nothing to show. Renders nothing for a text message. */
export function MessageMedia({ m, caption }: { m: MessageOut; caption?: string }) {
  const viewer = useMediaViewer();
  const url = mediaSrc(m);
  const mime = m.mime ?? "";
  // Each not-here reason gets its own placeholder, and none of them fetch.
  const { missing, removed, pending, kind } = mediaState(m);

  if (missing) {
    return (
      <MediaPlaceholder icon={<IconPhotoOff size={16} />}>
        {`${MEDIA_NOUNS[m.media_kind ?? ""] ?? "Attachment"}, not in the backup`}
      </MediaPlaceholder>
    );
  }
  if (removed) {
    return (
      <MediaPlaceholder icon={<IconTrash size={16} />}>
        Media removed (older than 1 year)
      </MediaPlaceholder>
    );
  }
  if (pending) {
    return (
      <MediaPlaceholder icon={<IconDeviceMobile size={16} />}>
        Media available after a full phone backup
      </MediaPlaceholder>
    );
  }
  if (kind === "image") {
    // Center the image, and round it via an overflow-clipped wrapper so the
    // corners are rounded on the picture itself (not just the frame) whatever
    // the aspect ratio. lineHeight:0 removes the inline-image baseline gap.
    return (
      <Center>
        <Box
          onClick={(e) => { e.stopPropagation(); viewer.open(m.msg_id); }}
          style={{ overflow: "hidden", borderRadius: "var(--mantine-radius-md)", lineHeight: 0, cursor: "zoom-in" }}
        >
          <Image
            src={url}
            alt={caption || "image"}
            fit="contain"
            maw={480}
            mah={360}
            w="auto"
            fallbackSrc="data:image/svg+xml;charset=utf-8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='90'%3E%3Crect width='100%25' height='100%25' fill='%23f1f3f5'/%3E%3C/svg%3E"
          />
        </Box>
      </Center>
    );
  }
  if (kind === "video") {
    // A click-to-open thumbnail (first frame via #t) with a play badge. The
    // full player lives in the lightbox, where ←/→ also page across media.
    return (
      <Center>
        <Box
          onClick={(e) => { e.stopPropagation(); viewer.open(m.msg_id); }}
          style={{ position: "relative", cursor: "zoom-in", lineHeight: 0, borderRadius: "var(--mantine-radius-md)", overflow: "hidden" }}
        >
          <video
            src={`${url}#t=0.1`}
            preload="metadata"
            style={{ maxHeight: 360, maxWidth: "100%", display: "block" }}
          />
          <Center style={{ position: "absolute", inset: 0 }}>
            <ActionIcon variant="filled" color="dark" radius="xl" size="xl" aria-label="Play video">
              <IconPlayerPlayFilled size={24} />
            </ActionIcon>
          </Center>
        </Box>
      </Center>
    );
  }
  // An explicit width, not 100%: The bubble is shrink-to-fit, so a percentage
  // resolves against the player's own tiny intrinsic width and collapses the
  // transport to ~50px. clamp() rather than one fixed size, because 260px is
  // all a phone bubble has room for and all a desktop one got, which left the
  // scrubber too short to aim at (feedback #3). The floor keeps both platforms
  // at the width the phone dictates, and maxWidth still yields to the bubble's
  // own indent on a narrow screen.
  //
  // `data-audio-msg` is how Enter reaches this element to toggle playback: See
  // toggleAudio in lib/media.
  if (kind === "audio") {
    return (
      <Stack gap={6} style={{ maxWidth: "100%", width: "clamp(260px, 70vw, 420px)" }}>
        <audio controls data-audio-msg={m.msg_id} src={url} style={{ width: "100%" }} />
        <VoiceTranscript m={m} />
      </Stack>
    );
  }
  if (kind === "file") {
    return (
      <Anchor href={url} target="_blank" rel="noreferrer">
        <Group gap={6}>
          <IconPaperclip size={16} />
          <Text size="sm">Attachment{mime ? ` · ${mime}` : ""}</Text>
        </Group>
      </Anchor>
    );
  }
  return null;
}

/** The summary's key points, one per line as transcribe_voice._clean wrote them.
 *
 *  One point is a sentence and gets no bullet: A lone marker reads as a list the
 *  reader has to check for a second item. Several get the list, which is the
 *  whole reason they are stored a line apart. */
function SummaryPoints({ summary }: { summary: string }) {
  const points = summary.split("\n").filter(Boolean);
  if (points.length < 2) return <Text fz={MSG_FZ} c="dimmed" mb={4}>{summary}</Text>;
  // `size` still sets the spacing and the marker, `fz` overrides only the type.
  return (
    <List size="sm" fz={MSG_FZ} spacing={2} withPadding c="dimmed" mb={4}>
      {points.map((p, i) => <List.Item key={i}>{p}</List.Item>)}
    </List>
  );
}

/** What a voice message says, for when you can't listen to it (app feedback #9).
 *
 *  Collapsed by default: The player is still the primary thing, and a wall of
 *  verbatim speech above every voice note would bury the conversation. The
 *  summary is the handle you decide on, so it stays open. A message under
 *  TRANSCRIBE_SUMMARY_MIN_WORDS has none, and is short enough to be its own. */
function VoiceTranscript({ m }: { m: MessageOut }) {
  const [open, setOpen] = useState(false);
  if (!m.transcript) return null;
  return (
    <Box onClick={(e) => e.stopPropagation()}>
      {m.transcript_summary && <SummaryPoints summary={m.transcript_summary} />}
      <Anchor
        component="button"
        type="button"
        size="xs"
        c="dimmed"
        onClick={() => setOpen((v) => !v)}
      >
        <Group gap={2} wrap="nowrap">
          {open ? <IconChevronDown size={13} /> : <IconChevronRight size={13} />}
          {open ? "Hide transcript" : `Transcript · ${m.transcript_words} words`}
        </Group>
      </Anchor>
      <Collapse in={open}>
        <Text fz={MSG_FZ} mt={4} style={{ whiteSpace: "pre-wrap" }}>{m.transcript}</Text>
      </Collapse>
    </Box>
  );
}


/** The per-message actions both frames offer, in one order: Reply, react, edit,
 *  save, then done. Each button appears only if its handler is given: That is
 *  how the card omits Done (its thread carries triage) and Saved omits Save.
 *  Edit has a second gate on top of that: It only exists for my own recent text
 *  messages, since WhatsApp accepts one nowhere else (see api/client canEdit).
 *
 *  `compact` is the bubble's row, which hangs outside a dense bubble, so it
 *  takes the smaller glyph. The BUTTON is the same size in both frames: A 28px
 *  target clears WCAG 2.5.8, and this row is the most-clicked thing in the app.
 *  Everything else: The labels, the disabled-react rule, the click-swallowing,
 *  is the same in both, and was duplicated in both until this. */
export function MessageActions({
  m, saved, compact, onReply, onReact, onEdit, onToggleSave, onArchive, ...rest
}: {
  m: MessageOut;
  saved?: boolean;
  compact?: boolean;
  onReply?: () => void;
  onReact?: () => void;
  // Rewrite this message. Only ever shown where canEdit(m) agrees, so a frame
  // can pass it unconditionally for every message it renders.
  onEdit?: () => void;
  onToggleSave?: (msgId: number) => void;
  onArchive?: () => void;
  // `m` here is the message, as everywhere else in this file, so Group's own
  // `m` (margin) is off the table; the two frames position with `style` anyway.
} & Omit<React.ComponentProps<typeof Group>, "m">) {
  const editable = !!onEdit && canEdit(m);
  if (!onReply && !onReact && !editable && !onToggleSave && !onArchive) return null;
  const sz = compact ? 16 : 18;
  // Don't let a button double as a click on the row it sits in: that would move
  // the keyboard cursor (and on a card, follow its link).
  const act = (fn: () => void) => (e: React.MouseEvent) => { e.stopPropagation(); fn(); };
  const iconProps = { variant: "subtle", color: "gray" } as const;

  return (
    <Group wrap="nowrap" {...rest}>
      {onReply && (
        <Tooltip label="Reply (r)" openDelay={400}>
          <ActionIcon {...iconProps} aria-label="Reply to message" onClick={act(onReply)}>
            <IconArrowBackUp size={sz} />
          </ActionIcon>
        </Tooltip>
      )}
      {onReact && (
        <Tooltip
          label={m.reactable ? "React (q)" : "Can't react (no message id)"}
          openDelay={400}
        >
          <ActionIcon
            {...iconProps}
            aria-label="React to message"
            disabled={!m.reactable}
            onClick={act(onReact)}
          >
            <IconMoodSmile size={sz} />
          </ActionIcon>
        </Tooltip>
      )}
      {editable && (
        <Tooltip label="Edit" openDelay={400}>
          <ActionIcon {...iconProps} aria-label="Edit message" onClick={act(onEdit!)}>
            <IconPencil size={sz} />
          </ActionIcon>
        </Tooltip>
      )}
      {onToggleSave && (
        <Tooltip label={saved ? "Saved, click to remove" : "Save (s)"} openDelay={400}>
          <ActionIcon
            {...iconProps}
            color={saved ? "brand" : "gray"}
            aria-label={saved ? "Remove bookmark" : "Save message"}
            aria-pressed={saved}
            onClick={act(() => onToggleSave(m.msg_id))}
          >
            {saved ? <IconBookmarkFilled size={sz} /> : <IconBookmark size={sz} />}
          </ActionIcon>
        </Tooltip>
      )}
      {onArchive && (
        // Last in the row: It removes the message from the open feed, so it sits
        // furthest from the ones you reach for while reading.
        <Tooltip label={m.archived ? "Mark not done (e)" : "Mark done (e)"} openDelay={400}>
          <ActionIcon
            {...iconProps}
            aria-label={m.archived ? "Mark message not done" : "Mark message done"}
            onClick={act(onArchive)}
          >
            {m.archived ? <IconArchiveOff size={sz} /> : <IconArchive size={sz} />}
          </ActionIcon>
        </Tooltip>
      )}
    </Group>
  );
}

export type Reaction = {
  actors: ReactionActor[]; emoji: string; count: number; mine: boolean;
  pending: boolean;
};

/** The pills for a message, with the reaction I've just sent folded in: The
 *  bridge round-trip takes seconds, and without this the message looks unchanged
 *  for all of it.
 *
 *  WhatsApp allows one reaction per person, so `pending` is a single emoji (or ""
 *  while I'm taking mine off): Whatever the server still thinks is mine comes off
 *  first, then the new one goes on. That is also why changing and removing are
 *  the same operation here.
 *
 *  Landing on a pill that already exists does NOT add to its tally. `mine` is
 *  "known to be mine", never "known to be someone else's" (db/schema.sql
 *  reactions.from_me), so a `false` there cannot license counting the pill's
 *  reactors as other people. It also cannot license counting them twice: Once the
 *  round-trip lands, that pill IS my reaction, and the placeholder outlives it by
 *  PENDING_REACTION_MS, which is how one heart briefly read as two. Under-claim
 *  for a second and let the server settle it. */
export function reactionsOf(m: MessageOut, pending?: string): Reaction[] {
  const out: Reaction[] = [];
  for (const r of m.reactions ?? []) {
    // Mine is on its way off whenever a change is in flight, whichever emoji it
    // lands on: The old pill either loses a reactor or goes entirely.
    const leaving = pending !== undefined && r.mine;
    const count = leaving ? r.count - 1 : r.count;
    // I leave the pill's roster with my reaction, so the "who reacted" list
    // never names me under an emoji I have already moved away from.
    const actors = leaving ? r.actors.filter((a) => !a.me) : r.actors;
    if (count > 0) {
      out.push({ ...r, actors, count, mine: r.mine && !leaving, pending: false });
    }
  }
  if (!pending) return out;
  const at = out.findIndex((r) => r.emoji === pending);
  const me: ReactionActor = { id: null, me: true };
  if (at < 0) {
    out.push({ actors: [me], emoji: pending, count: 1, mine: true, pending: true });
  } else {
    const r = out[at];
    out[at] = {
      ...r,
      actors: r.actors.some((a) => a.me) ? r.actors : [...r.actors, me],
      mine: true, pending: true,
    };
  }
  return out;
}

/** One emoji tally, WhatsApp-style. Its frame decides where it sits: The card
 *  hangs them off its bottom border, the bubble tucks them under it.
 *
 *  With `onClick` the pill is a button. What that click does depends on where the
 *  pill is: On a message it OPENS the reaction sheet (`opens`), because the tally
 *  alone never says who reacted; inside that sheet it toggles, which is what it
 *  used to do everywhere. Mine is outlined in the accent either way. */
export function ReactionPill({ r, h, onClick, opens }: {
  r: Reaction;
  h: number;
  onClick?: (emoji: string) => void;
  opens?: boolean;
}) {
  const style = {
    background: "var(--ut-panel)",
    border: `1px solid ${r.mine ? "var(--ut-accent)" : "var(--ut-line2)"}`,
    borderRadius: "var(--mantine-radius-xl)",
    boxShadow: "var(--mantine-shadow-xs)",
    // Not confirmed by WhatsApp yet: Show it, but visibly unsettled.
    opacity: r.pending ? 0.5 : undefined,
  };
  const body = (
    <>
      <span style={{ fontSize: 15, lineHeight: 1 }}>{r.emoji}</span>
      {r.count > 1 && <Text span size="xs" c="dimmed" lh={1}>{r.count}</Text>}
    </>
  );
  const title = r.pending ? "Sending…"
    : opens ? "See who reacted"
    : r.mine ? "Your reaction, click to remove"
    : onClick ? "React with this" : undefined;

  if (!onClick) {
    return (
      <Group gap={4} wrap="nowrap" px={6} h={h} align="center" title={title} style={style}>
        {body}
      </Group>
    );
  }
  return (
    <Group
      renderRoot={(props) => <button type="button" {...props} />}
      gap={4}
      wrap="nowrap"
      px={6}
      h={h}
      align="center"
      title={title}
      aria-label={title}
      aria-pressed={r.mine}
      // The pill sits inside a row that syncs the keyboard cursor on click, and
      // reacting is not the same as selecting that row.
      onClick={(e: React.MouseEvent) => { e.stopPropagation(); onClick(r.emoji); }}
      style={{ ...style, cursor: "pointer", font: "inherit", color: "inherit" }}
    >
      {body}
    </Group>
  );
}

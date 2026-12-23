import { Group, Text, Tooltip } from "@mantine/core";
import { Fragment } from "react";
import { IconCornerDownRight, IconCrown } from "@tabler/icons-react";
import { Link } from "react-router-dom";
import { ThreadCard } from "../api/client";
import { useText } from "../lib/contacts";
import { useLongPress } from "../lib/useLongPress";
import { CardActions } from "./CardActions";
import { Avatar } from "./Avatar";

// A whole thread, standing in for its messages in the chat feed.
//
// The card IS the thread here: Everything in it is off the feed, and this row
// with the title, the faces and the size is all of it you see until you open it
// (the design port). Sits at its newest message, so a thread still being
// added to stays at the bottom of the feed rather than back at the hour it
// opened. Only threads under MIN_THREAD_CARD stay loose as plain bubbles.
export function ThreadInline({
  t, focused, onArchive, onSnooze, onMute, onLongPress, ...rest
}: {
  t: ThreadCard;
  // The j/k cursor is on this card (stage 5): It walks the cards and the
  // messages as one list, so the card wears the ring a bubble would.
  focused: boolean;
  onArchive?: () => void;
  onSnooze?: () => void;
  onMute?: () => void;
  // Touch only: Press and hold for the actions the corner buttons hold on
  // desktop. Undefined on a pointer, where those buttons are right there.
  onLongPress?: () => void;
}) {
  const T = useText();
  // `style` separately: this card has its own, and a blind spread would drop it.
  const { style: pressStyle, ...press } = useLongPress(onLongPress);
  const title = t.summary ? T.text(t.summary)
    : t.label ?? (T.rich(t.preview) || "(media only)");
  // The server ranks these: Me first, then people from my address book, then by
  // talk volume, and says which of them to set in bold here. So the name that
  // reads first on the card is the reason to open it, not the loudest stranger
  // in the group. "You" leads whenever I answered in there myself.
  const lead = new Set(t.vip_senders);
  const who = t.top_senders
    .map((s) => ({ name: T.name(s), lead: lead.has(s) }))
    .filter((p) => p.name);
  // The card names three. n_senders counts everyone under the same lens. Without
  // the remainder a 12-person thread reads as a 3-person one.
  const more = Math.max(0, t.n_senders - who.length);
  // n_msgs is what the current lens shows, not how big the thread is: A
  // 6-message thread with 5 marked done says 1 here, matching the feed under it
  // and the drill-down behind it. `who` is scoped the same way. The rest is
  // named rather than hidden: Without it the card reads as a 1-message thread,
  // which is the one thing it isn't (the size is why it has a card at all).
  const n = t.n_msgs;
  return (
    <Link
      to={`/threads/${t.thread_id}`}
      className="ut-card"
      data-focused={focused || undefined}
      style={{
        alignItems: "center",
        background: "var(--ut-soft)",
        borderRadius: "var(--mantine-radius-md)",
        // The outer ring is the bubble's, so one cursor reads as one cursor
        // however it is framed. The inset edge the card always has stays.
        boxShadow: focused
          ? "inset 0 0 0 1px var(--ut-mid), 0 0 0 2.5px var(--ut-ring-soft)"
          : "inset 0 0 0 1px var(--ut-mid)",
        color: "var(--ut-deep)",
        display: "flex",
        gap: 8,
        // The received bubble's column, exactly (MessageBubble). A card stands
        // in for messages that arrived, so it is one of them: Full width made it
        // read as chrome across the feed rather than as something someone said.
        maxWidth: "min(var(--ut-bubble-cap), 78%)",
        // The bubble's own run spacing (MessageBubble): a card stands in the feed
        // where a run of messages would, so it keeps the same air above it.
        margin: "12px 2px 4px",
        opacity: t.archived ? 0.6 : 1,
        padding: "8px 12px",
        position: "relative",
        textDecoration: "none",
        ...pressStyle,
      }}
      {...rest}
      {...press}
    >
      <IconCornerDownRight size={15} style={{ flex: "none" }} />
      <div style={{ flex: 1, minWidth: 0 }}>
        {/* Two lines, not one: The title is a summary sentence now, and on a
            phone one line cut most of them off mid-thought. */}
        <Text
          fz={13.5} fw={700} lineClamp={2}
          style={{ letterSpacing: "-0.015em" }}
        >
          {title}
        </Text>
        <Group gap={6} wrap="nowrap" mt={2}>
          {/* The faces say who is in it before you read the names: The same
              trick the chat list plays with one avatar, at thread scale. */}
          {/* No gap: The faces OVERLAP, and a negative one isn't valid CSS,
              each face after the first pulls itself left instead. */}
          <Group gap={0} wrap="nowrap" style={{ flex: "none" }}>
            {who.slice(0, 3).map((p, i) => (
              <div key={p.name} style={{ marginLeft: i ? -8 : 0, boxShadow: "0 0 0 2px var(--ut-soft)", borderRadius: "50%" }}>
                <Avatar id={p.name} name={p.name} size={19} />
              </div>
            ))}
          </Group>
          <Text fz={12} fw={500} c="dimmed" lineClamp={1}>
            {n} message{n === 1 ? "" : "s"}
            {t.n_done > 0 && ` (+${t.n_done} done)`}
            {who.map((p, i) => (
              <Fragment key={p.name}>
                {i === 0 ? " · " : ", "}
                <Text span inherit fw={p.lead ? 800 : 600}>{p.name}</Text>
              </Fragment>
            ))}
            {more > 0 && ` · +${more} more`}
          </Text>
        </Group>
      </div>
      {/* Someone I have in my address book is in this one: The card's reason to
          be read before the ones around it. A sticker on the corner rather than
          an icon in the title, which at 14px next to bold text was there and
          invisible; straddling the edge (the reaction pills' trick) keeps it off
          the hover actions, which sit centred on the same side. */}
      {t.vip && (
        <Tooltip label="Someone in your contacts is in this thread" openDelay={400}>
          <div
            aria-label="Someone in your contacts is in this thread"
            style={{
              alignItems: "center", background: "var(--ut-accent)",
              borderRadius: "50%", boxShadow: "var(--ut-shadow-s)",
              color: "var(--ut-on-accent)", display: "flex", height: 20, justifyContent: "center",
              position: "absolute", right: 10, top: -6, width: 20,
            }}
          >
            <IconCrown size={12} />
          </div>
        </Tooltip>
      )}
      {t.n_unread > 0 && (
        <Text
          span
          title={`${t.n_unread} new on WhatsApp`}
          style={{
            background: "var(--ut-accent)", color: "var(--ut-on-accent)",
            borderRadius: "var(--mantine-radius-xl)",
            flex: "none", fontSize: 11, fontWeight: 700, padding: "1px 8px",
          }}
        >
          {t.n_unread}
        </Text>
      )}
      <CardActions
        onArchive={onArchive}
        onSnooze={onSnooze}
        onMute={onMute}
        muted={t.muted}
        archiveLabel="Mark thread done (e)"
        style={{
          background: "var(--ut-panel)", borderRadius: "var(--mantine-radius-sm)", padding: 1,
          right: 6, top: "50%", transform: "translateY(-50%)",
        }}
      />
    </Link>
  );
}

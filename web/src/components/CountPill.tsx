type Props = { nNew: number; nOpen: number };

// The two read-state axes in one pill (the design port): A filled accent
// segment for New (WhatsApp's own unread, which decays when you look) and a
// neutral segment for Open, the triage state you control. Nesting them says
// New ⊆ Open without a legend, which two separate badges never managed.
//
// Our two axes have different owners, so unlike the design they CAN disagree:
// archiving here clears WhatsApp's unread through the bridge's write-back, and
// while that write-back is down (it has been) a chat sits at new > 0, open = 0.
// A pill with only the accent segment is that state, honestly rendered.
export function CountPill({ nNew, nOpen }: Props) {
  if (!nNew && !nOpen) return null;
  const title = [
    nNew ? `${nNew} new on WhatsApp` : "",
    nOpen ? `${nOpen} open` : "",
  ].filter(Boolean).join(" · ");
  return (
    <span
      title={title}
      style={{
        alignItems: "stretch",
        borderRadius: "var(--mantine-radius-sm)",
        display: "inline-flex",
        flex: "none",
        fontSize: 11.5,
        fontWeight: 700,
        height: 21,
        lineHeight: "21px",
        overflow: "hidden",
        // The outline stands in for the accent segment's weight when there is
        // nothing new, so a row of pills keeps one silhouette.
        boxShadow: nNew ? undefined : "inset 0 0 0 1.5px var(--ut-line2)",
      }}
    >
      {nNew > 0 && <Seg n={nNew} accent />}
      {nOpen > 0 && <Seg n={nOpen} />}
    </span>
  );
}

function Seg({ n, accent = false }: { n: number; accent?: boolean }) {
  return (
    <span
      style={{
        background: accent ? "var(--ut-accent)" : "var(--ut-chip)",
        color: accent ? "var(--ut-on-accent)" : "var(--ut-muted)",
        display: "block",
        minWidth: 21,
        padding: "0 6px",
        textAlign: "center",
      }}
    >
      {n}
    </span>
  );
}

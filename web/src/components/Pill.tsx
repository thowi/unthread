// A header toggle. Not a Switch: At this size the label and the state have to
// share one target, and the design's filled/outlined pill says "on" with less
// furniture than a track and a knob. Shared by the conversation and the thread
// view, which carry the same "Open only" lens.
export function Pill({
  on, onClick, title, children,
}: {
  on: boolean;
  onClick: () => void;
  title?: string;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      aria-pressed={on}
      style={{
        alignItems: "center", background: on ? "var(--ut-soft)" : "transparent",
        border: `1px solid ${on ? "transparent" : "var(--ut-line2)"}`,
        borderRadius: "var(--mantine-radius-xl)",
        color: on ? "var(--ut-deep)" : "var(--ut-muted)",
        cursor: "pointer", display: "flex", flex: "none", fontSize: 12,
        // Less padding on the dot's side: the dot already carries its own air.
        fontWeight: 700, gap: 6, height: 32, padding: "0 12px 0 8px",
        whiteSpace: "nowrap",
      }}
    >
      <span
        style={{
          background: on ? "var(--ut-accent)" : "var(--ut-line2)",
          borderRadius: "50%", flex: "none", height: 8, width: 8,
        }}
      />
      {children}
    </button>
  );
}

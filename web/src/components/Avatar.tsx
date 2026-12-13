import { avatarColor, initials } from "../lib/senderColor";

type Props = {
  // What the colour is derived from: The chat's id, not its name, so renaming
  // a group doesn't change the circle you have learned to look for.
  id: string;
  name: string | null;
  size?: number;
};

// A chat's stand-in for a profile picture. WhatsApp never hands photos to the
// bridge and the design doesn't use any either, so a row is identified by two
// initials on a stable colour.
export function Avatar({ id, name, size = 46 }: Props) {
  return (
    <div
      aria-hidden
      style={{
        alignItems: "center",
        background: avatarColor(id),
        borderRadius: "50%",
        color: "var(--ut-on-accent)",
        display: "flex",
        flex: "none",
        fontSize: size * 0.34,
        fontWeight: 700,
        height: size,
        justifyContent: "center",
        letterSpacing: "-0.01em",
        width: size,
      }}
    >
      {initials(name)}
    </div>
  );
}

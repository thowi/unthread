// Per-person colour: one hue wheel, two roles. A sender's NAME is written in a
// hue so participants in a group are told apart at a glance. Their AVATAR is
// filled with the same hue, darker and muted, so the face and the name agree
// instead of being two unrelated colours for one person.
//
// Both were curated lists before: 12 Mantine hues for names, 8 hand-picked
// fills for avatars, from different palettes and of different sizes, so the two
// could never line up and the 8 collided constantly. Measured on the 102 chats
// active in the last 90 days, 8 slots put 18 chats on one colour.
//
// OKLCH, so one lightness across the wheel really means one lightness: In HSL a
// yellow at 55% reads far brighter than a blue at 55%, and the initials on it
// stop being legible. Chroma is specified a little past what sRGB holds for the
// tightest hues (cyan). The browser clamps those, keeping hue and lightness,
// which are what carry identity and contrast: Exactly as written.
//
// Contrast, worst case over every slot: White initials on a fill 4.47:1, a name
// 6.66:1 on the light panel and 8.85:1 on the dark one. All AA. The old fills
// bottomed out at 3.81, which the small avatars never passed.

// 17 hues, each in a muted and a vivid version: 34 slots. Two dimensions rather
// than one long hue ramp, because past ~17 hues the neighbours stop being
// tellable apart, while a grey-blue against a saturated blue is obvious at any
// size. Chroma is the second dimension and not lightness, so BOTH tiers keep the
// same contrast: A lightness ramp would have bought its variety by making half
// the avatars fail on their initials.
//
// 17 and not 16: `hash` is a base-31 polynomial, whose low bits clump on a
// power-of-two modulus.
//
// This does not make a colour unique, and can't: 102 chats over 34 slots is
// three apiece, and any hash lands where it lands. What it does is shrink the
// worst pile-up: Measured over those 102 chats, the biggest set sharing one
// colour goes 18 → 7.
const HUES = 17;
const SLOTS = HUES * 2;

// Off pure red, so slot 0 isn't the one colour that reads as an alert.
const HUE_OFFSET = 12;

function hash(s: string): number {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (Math.imul(h, 31) + s.charCodeAt(i)) | 0;
  return Math.abs(h);
}

/** The (hue, chroma tier) an id owns, stable for the life of that id. `mute`
 *  scales the chroma each role asks for, so the two tiers stay one design. */
function slotOf(id: string): { h: string; mute: number } {
  const slot = hash(id) % SLOTS;
  return {
    h: (((slot % HUES) * (360 / HUES)) + HUE_OFFSET).toFixed(1),
    mute: slot < HUES ? 1 : 0.48,
  };
}

/** A CSS colour for a sender's name, or undefined when there's no id to hash
 *  (1:1 chats / own messages fall back to the default text colour). Darker on
 *  the light panel, lighter on the dark one. */
export function senderColor(id: string | null | undefined): string | undefined {
  if (!id) return undefined;
  const { h, mute } = slotOf(id);
  return `light-dark(oklch(0.45 ${0.115 * mute} ${h}), oklch(0.8 ${0.105 * mute} ${h}))`;
}

/** The fill for a chat/person avatar: The same slot as that id's name, dropped
 *  to a lightness white initials sit on. Same id → same colour, so a chat keeps
 *  its colour between sessions and is recognisable before you read the name. */
export function avatarColor(id: string): string {
  const { h, mute } = slotOf(id);
  return `oklch(0.55 ${0.115 * mute} ${h})`;
}

/** Up to two initials for an avatar ("Familie Muster" → "FM"). Words that start
 *  with punctuation are skipped, or "Konzerte & Gigs" reads "K&". A chat we only
 *  know by a raw JID falls back to "?". */
export function initials(name: string | null | undefined): string {
  const words = (name ?? "").split(/\s+/).filter((w) => /^[\p{L}\p{N}]/u.test(w));
  return words.slice(0, 2).map((w) => w[0]).join("").toUpperCase() || "?";
}

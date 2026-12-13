// How big a message made of nothing but emoji is drawn. WhatsApp does the same:
// A bare "😂" is a reaction, not a sentence, and at body size it reads as a typo.
// The scale falls as the count rises, so three still fit a narrow bubble.

// One grapheme cluster that is an emoji. Extended_Pictographic covers the
// ordinary ones (ZWJ sequences and skin tones come inside the same cluster),
// Regional_Indicator the flags, and U+20E3 the keycaps (whose digit is the one
// reason a cluster may legitimately carry a number).
const EMOJI = /\p{Extended_Pictographic}|\p{Regional_Indicator}|⃣/u;

// Emoji are graphemes, not characters: [..."👍🏽"] is two code points and
// [..."👨‍👩‍👧"] is five, so only a segmenter counts what a reader sees as one.
const SEGMENTER = new Intl.Segmenter(undefined, { granularity: "grapheme" });

// Longest emoji-only body worth measuring. A family ZWJ sequence is ~11 code
// units, so three of them still fit, and ordinary prose bails before segmenting.
const MAX_LEN = 40;

const SCALE = [4, 3, 2];

/** The font-size multiplier for `text`: 4x for one emoji, 3x for two, 2x for
 *  three, 1 for anything else (including one emoji with a word beside it). */
export function emojiScale(text: string): number {
  const t = text.trim();
  if (!t || t.length > MAX_LEN) return 1;
  let n = 0;
  for (const { segment } of SEGMENTER.segment(t)) {
    if (!segment.trim()) continue;   // spaces between emoji don't disqualify
    if (!EMOJI.test(segment) || /\p{L}/u.test(segment)) return 1;
    if (++n > SCALE.length) return 1;
  }
  return n === 0 ? 1 : SCALE[n - 1];
}

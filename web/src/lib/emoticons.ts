import { emoticon } from "emoticon";
import { nameToEmoji } from "gemoji";

// Two ways to type an emoji you cannot type. `:)` becomes 😃, the way chat
// clients have done it since ICQ, and `:pray:` becomes 🙏, the way GitHub and
// Slack do it.
//
// Both tables are wooorm's (MIT) and both are gemoji underneath, so the two
// spellings of one emoji agree and keeping either current stays someone else's
// job. 29 faces with the ~320 ways people draw them, 1913 named emoji.

// Two entries the emoticon table gets wrong for a message box.
//
// `man` is the `:3` family, which gemoji resolves to 👨. Nobody means that by
// it. The face people are drawing is a cat, and leaving the token alone beats
// swapping gemoji's opinion for mine.
//
// `no_mouth` is a bare `:-` → 😶, and a lone `:-` before a space is far more
// often the first half of an emoticon the typist is still writing.
const DROPPED = new Set(["man", "no_mouth"]);

const BY_SPELLING = new Map<string, string>(
  emoticon
    .filter((e) => !DROPPED.has(e.name))
    .flatMap((e) => e.emoticons.map((a): [string, string] => [a, e.emoji])),
);

// A Map, not the plain object gemoji ships, so a name like `constructor` looks
// up as a miss instead of finding something off Object.prototype.
const BY_NAME = new Map<string, string>(Object.entries(nameToEmoji));

// What a shortcode name is made of, as the table itself spells them: `pray`,
// `ok_hand`, `+1`.
const NAME = /^[a-z0-9_+-]+$/;

// A colon straight after a letter or digit is punctuation ("Note:", "9:30:00"),
// so a shortcode has to open on a word boundary. This is what keeps `3:100:2` a
// ratio rather than a 💯.
const WORD = /[\p{L}\p{N}]/u;

// What ends an emoticon. Word characters do not: `:)x` is not a face, and a
// message about a `C:\Users` path should keep its backslash.
const SPACE = /\s/;

type Hit = { start: number; emoji: string };

/** The emoji for the `:name:` shortcode ending at `end`, and where it starts. */
function shortcodeAt(text: string, end: number): Hit | null {
  if (text[end - 1] !== ":") return null;
  const open = text.lastIndexOf(":", end - 2);
  if (open < 0 || (open > 0 && WORD.test(text[open - 1]))) return null;
  const name = text.slice(open + 1, end - 1);
  const emoji = NAME.test(name) ? BY_NAME.get(name) : undefined;
  return emoji ? { start: open, emoji } : null;
}

/** The emoji for the whitespace-delimited run of characters ending at `end`,
 *  and where that run starts. Null when it is not an emoticon. */
function emoticonAt(text: string, end: number): Hit | null {
  let start = end;
  while (start > 0 && !SPACE.test(text[start - 1])) start--;
  const emoji = BY_SPELLING.get(text.slice(start, end));
  return emoji ? { start, emoji } : null;
}

export type Swap = { text: string; caret: number };

/** `text` and the new caret after the character just typed at `caret` completed
 *  an emoji, or null if it did not.
 *
 *  A shortcode swaps on its own closing colon, because that colon says the name
 *  is finished and nothing else it could grow into is a name.
 *
 *  An emoticon has no such marker, so the trigger is the space (or newline)
 *  after it. A `:` and a `)` are two thirds of `:)` and also of `:))`, and
 *  swapping the moment a spelling matches would rewrite the message under the
 *  typist's fingers. A space says they are done with the word. */
export function swapAtCaret(text: string, caret: number): Swap | null {
  const short = shortcodeAt(text, caret);
  if (short) {
    return {
      text: text.slice(0, short.start) + short.emoji + text.slice(caret),
      caret: short.start + short.emoji.length,
    };
  }
  if (caret < 2 || !SPACE.test(text[caret - 1])) return null;
  const hit = emoticonAt(text, caret - 1);
  if (!hit) return null;
  return {
    text: text.slice(0, hit.start) + hit.emoji + text.slice(caret - 1),
    caret: hit.start + hit.emoji.length + 1,
  };
}

/** `text` with a trailing emoticon or shortcode swapped for its emoji.
 *
 *  For the send path, because the end of a message is where one most often sits
 *  ("thanks :)") and is the one place no space ever arrives to trigger the swap
 *  above. It catches a pasted `:pray:` too. */
export function swapTrailing(text: string): string {
  const hit = shortcodeAt(text, text.length) ?? emoticonAt(text, text.length);
  return hit ? text.slice(0, hit.start) + hit.emoji : text;
}

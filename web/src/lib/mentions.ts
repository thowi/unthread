// Composing an @-mention.
//
// On the wire a mention is two things at once: The bare id sits in the message
// text (`@261600000006856`), and the full JID rides beside it so the recipients'
// clients know who was pinged. The app only ever handles the first half. The
// second is resolved server-side at enqueue (server._mention_jids), because
// whether an id is a LID or a phone number is a fact about the archive.
//
// The box shows names and the text it holds keeps the digits: mentionCodec
// converts between the two, so drafts, edits and sends only ever see the wire
// format. What the reader sees is the same direction as toDisplay, and already
// existed: lib/contacts resolveMentions.

// What a mention token is made of after the `@`. Digits are what actually goes
// in, but a name is what you type to find it, so letters and the separators that
// show up in one are all part of the same token.
const TOKEN = /[\p{L}\p{N}_'’.+-]/u;

/** The @-token the caret is sitting in, or null.
 *
 *  `start` is the index of the `@` itself, so a pick replaces from there. An `@`
 *  mid-word opens nothing, which is what keeps an email address out of this. */
export function mentionAt(
  text: string, caret: number,
): { start: number; query: string } | null {
  let i = caret;
  while (i > 0 && TOKEN.test(text[i - 1])) i--;
  if (i === 0 || text[i - 1] !== "@") return null;
  const start = i - 1;
  if (start > 0 && !/\s/.test(text[start - 1])) return null;
  return { start, query: text.slice(i, caret) };
}

/** `text` with the token at `start`..`caret` replaced by a mention of `label`,
 *  and where the caret goes: Past the trailing space, ready for the next word. */
export function applyMention(
  text: string, start: number, caret: number, label: string,
): { text: string; caret: number } {
  const inserted = `@${label} `;
  return {
    text: text.slice(0, start) + inserted + text.slice(caret),
    caret: start + inserted.length,
  };
}

/** The people whose name or id matches `query`, best first, capped for a list
 *  you skim rather than scroll. An empty query offers the most recent speakers,
 *  which is what typing a bare `@` should show. */
export function matchPeople<T extends { id: string; name: string }>(
  people: readonly T[], query: string, limit: number,
): T[] {
  const q = query.trim().toLowerCase();
  if (!q) return people.slice(0, limit);
  // A name that STARTS with what you typed before one that merely contains it:
  // Typing "an" means Anna far more often than it means Alexander Brand.
  const starts: T[] = [];
  const holds: T[] = [];
  for (const p of people) {
    const name = p.name.toLowerCase();
    if (name.startsWith(q) || p.id.startsWith(q)) starts.push(p);
    else if (name.includes(q)) holds.push(p);
    if (starts.length >= limit) break;
  }
  return [...starts, ...holds].slice(0, limit);
}

// An `@` opens a mention only at the start or after whitespace, the rule the
// server applies to what it sends (server._SEND_MENTION_RE).
const WIRE_RE = /(?<!\S)@(\d{5,})(?!\d)/g;

const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Converts a message between the wire format (`@<digits>`) and what the box
 *  shows (`@<name>`), for the people of one chat.
 *
 *  Only people with a real name take part. Two with the same name map back to
 *  the first one in `people`, which the server orders most recent first. A name
 *  typed in full counts as a mention, a partial one is plain text. */
export function mentionCodec(people: readonly { id: string; name: string }[]) {
  const byId = new Map<string, string>();
  const byName = new Map<string, string>();
  for (const p of people) {
    if (!p.name.trim() || p.name === p.id) continue;
    if (!byId.has(p.id)) byId.set(p.id, p.name);
    if (!byName.has(p.name)) byName.set(p.name, p.id);
  }
  // Longest first, so "Anna Müller" wins over an "Anna" that is its prefix.
  const names = [...byName.keys()].sort((a, b) => b.length - a.length);
  const nameRe = names.length ? new RegExp(
    `(?<!\\S)@(${names.map(escape).join("|")})(?![\\p{L}\\p{N}])`, "gu") : null;
  return {
    toDisplay: (wire: string) => wire.replace(
      WIRE_RE, (m, id: string) => (byId.has(id) ? `@${byId.get(id)}` : m)),
    toWire: (shown: string) => (nameRe
      ? shown.replace(nameRe, (_, name: string) => `@${byName.get(name)}`)
      : shown),
    /** `shown` cut into plain runs and mentions, for the highlight layer. */
    parts: (shown: string) => {
      if (!nameRe) return [{ text: shown, mention: false }];
      const out: { text: string; mention: boolean }[] = [];
      let at = 0;
      for (const m of shown.matchAll(nameRe)) {
        out.push({ text: shown.slice(at, m.index), mention: false });
        out.push({ text: m[0], mention: true });
        at = m.index + m[0].length;
      }
      out.push({ text: shown.slice(at), mention: false });
      return out;
    },
  };
}

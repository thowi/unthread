import { createElement, Fragment } from "react";
import type { ReactNode } from "react";
import { findLinks, linkNode } from "./linkify";

// A message body, formatted the way WhatsApp formats it. WhatsApp accepts
// *bold*, _italic_, ~strikethrough~, `code`, a ```fenced``` block, `> ` quotes
// and hyphen/number lists, and the archive is full of all of them. Left alone
// they are punctuation standing in the middle of the sentence.
//
// Written here rather than installed. Every package that does this returns an
// HTML STRING for dangerouslySetInnerHTML, which is both an injection hole on
// text other people wrote and impossible to compose with the links, which are
// React elements carrying handlers of their own (lib/linkify).

// The markers that nest inside each other. Only the element differs.
const TAG: Record<string, "strong" | "em" | "s"> = { "*": "strong", _: "em", "~": "s" };

// A marker only counts on a word boundary, so `9_000_000` stays a number and
// `snake_case_name` stays a name. WhatsApp draws the line in the same place:
// mid*word* markers do not format there either.
const WORD = /[\p{L}\p{N}]/u;

const FENCE = "```";
const QUOTE = /^>\s/;
const BULLET = /^[-*]\s/;
const NUMBER = /^\d{1,9}\.\s/;

// This text lands on four grounds (a card and my own accent-filled bubble, each
// in both color schemes), so none of it may name a color. A mix of
// `currentColor` is legible on all four by construction.
const FILL = "color-mix(in srgb, currentColor 11%, transparent)";
const RULE = "color-mix(in srgb, currentColor 32%, transparent)";

const CODE: React.CSSProperties = {
  background: FILL, borderRadius: 4, fontSize: "0.92em", padding: "0 3px",
};
// `pre` is the one element here that does not inherit the frame's pre-wrap: the
// browser's own `white-space: pre` wins, and a long line would then run out of
// the bubble sideways.
const BLOCK: React.CSSProperties = {
  background: FILL, borderRadius: 6, fontSize: "0.92em", margin: "4px 0",
  overflowWrap: "anywhere", padding: "6px 8px", whiteSpace: "pre-wrap",
};
const BAR: React.CSSProperties = {
  borderLeft: `3px solid ${RULE}`, margin: "3px 0", paddingLeft: 10,
};
const LIST: React.CSSProperties = { margin: "3px 0", paddingInlineStart: "1.5em" };

/** One line's inline formatting: The three nesting markers, `code`, and the
 *  bare URLs under all of them.
 *
 *  `linkAsText` leaves a URL as its characters instead of an anchor. Every
 *  caller that wants that is drawing INSIDE a row that is itself a link (a chat
 *  row, a thread card, a search hit), and an <a> inside an <a> is invalid HTML
 *  that breaks the row's own click. */
function renderLine(line: string, linkAsText = false): ReactNode[] {
  const links = findLinks(line);
  // A marker inside a URL belongs to the URL. Asked first, which is what keeps
  // the `_b_` in `example.com/a_b_c` out of italics.
  const inLink = (i: number) => links.some((l) => i >= l.start && i < l.end);
  let key = 0;

  // [from,to) with its links as anchors. No markers are left in it by now.
  const plain = (from: number, to: number): ReactNode[] => {
    const out: ReactNode[] = [];
    let at = from;
    for (const l of links) {
      if (l.start < at || l.end > to) continue;
      if (l.start > at) out.push(line.slice(at, l.start));
      out.push(linkAsText ? l.raw : linkNode(l.raw, key++));
      at = l.end;
    }
    if (at < to) out.push(line.slice(at, to));
    return out;
  };

  // Where a run opened by `mark` at `from` closes, or -1 if it never does.
  const closerOf = (mark: string, from: number, to: number): number => {
    for (let j = from + 2; j < to; j++) {
      if (line[j] !== mark || inLink(j)) continue;
      if (/\s/.test(line[j - 1])) continue;   // `*a *` closes on nothing
      if (j + 1 < line.length && WORD.test(line[j + 1])) continue;
      return j;
    }
    return -1;
  };

  const scan = (from: number, to: number): ReactNode[] => {
    const out: ReactNode[] = [];
    let at = from;   // start of the run that has no markers in it yet
    let i = from;
    while (i < to) {
      const ch = line[i];
      const code = ch === "`";
      const opens = (code || ch in TAG)
        && !inLink(i)
        && (i === 0 || !WORD.test(line[i - 1]))
        && i + 1 < to && line[i + 1] !== ch && !/\s/.test(line[i + 1]);
      const close = opens ? closerOf(ch, i, to) : -1;
      if (close < 0) { i++; continue; }
      if (i > at) out.push(...plain(at, i));
      // Nothing formats inside `code`. It is there to show the characters.
      out.push(code
        ? <code key={key++} style={CODE}>{line.slice(i + 1, close)}</code>
        : createElement(TAG[ch], { key: key++ }, scan(i + 1, close)));
      at = i = close + 1;
    }
    if (at < to) out.push(...plain(at, to));
    return out;
  };

  return scan(0, line.length);
}

/** Several lines as one run of text, keeping the breaks between them. The frame
 *  renders with `white-space: pre-wrap`, so a newline is all a break needs. */
function joinLines(lines: string[]): ReactNode[] {
  return lines.map((l, i) => (
    <Fragment key={i}>{i > 0 && "\n"}{renderLine(l)}</Fragment>
  ));
}

const item = (text: string, i: number) => <li key={i}>{renderLine(text)}</li>;

/** The block structures in a chunk with no code fence in it: Quotes, lists, and
 *  the ordinary lines around them. */
function renderChunk(chunk: string): ReactNode[] {
  const lines = chunk.split("\n");
  const starts = (l: string) => QUOTE.test(l) || BULLET.test(l) || NUMBER.test(l);
  const out: ReactNode[] = [];
  let i = 0;
  while (i < lines.length) {
    const key = out.length;
    if (QUOTE.test(lines[i])) {
      const body: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i])) body.push(lines[i++].slice(2));
      out.push(<blockquote key={key} style={BAR}>{joinLines(body)}</blockquote>);
    } else if (BULLET.test(lines[i])) {
      const items: string[] = [];
      while (i < lines.length && BULLET.test(lines[i])) items.push(lines[i++].slice(2));
      out.push(<ul key={key} style={LIST}>{items.map(item)}</ul>);
    } else if (NUMBER.test(lines[i])) {
      // Start at the number the sender wrote, so a list resumed after a photo
      // still counts up from where it left off.
      const first = parseInt(lines[i], 10);
      const items: string[] = [];
      while (i < lines.length && NUMBER.test(lines[i])) {
        items.push(lines[i].slice(NUMBER.exec(lines[i])![0].length));
        i++;
      }
      out.push(<ol key={key} start={first} style={LIST}>{items.map(item)}</ol>);
    } else {
      const run: string[] = [];
      while (i < lines.length && !starts(lines[i])) run.push(lines[i++]);
      // The blank line left where a block met its neighbor is the block's own
      // margin now, so an empty run contributes nothing.
      if (run.join("")) out.push(<Fragment key={key}>{joinLines(run)}</Fragment>);
    }
  }
  return out;
}

/** The text split on ```fences```, in order. An unclosed fence is not a fence:
 *  it stays the characters it is. The newline ending the line before a fence and
 *  the one starting the line after it are the fence's own break, not blank
 *  lines. */
function chunks(text: string): { code: boolean; text: string }[] {
  const out: { code: boolean; text: string }[] = [];
  let i = 0;
  while (i < text.length) {
    const open = text.indexOf(FENCE, i);
    const close = open < 0 ? -1 : text.indexOf(FENCE, open + FENCE.length);
    let chunk = text.slice(i, close < 0 ? text.length : open);
    if (i > 0) chunk = chunk.replace(/^\n/, "");
    if (close >= 0) chunk = chunk.replace(/\n$/, "");
    if (chunk) out.push({ code: false, text: chunk });
    if (close < 0) break;
    out.push({
      code: true,
      text: text.slice(open + FENCE.length, close).replace(/^\n/, "").replace(/\n$/, ""),
    });
    i = close + FENCE.length;
  }
  return out;
}

/** A message body with its WhatsApp formatting applied. Drop-in for linkify,
 *  which it does itself. The frame keeps its `white-space: pre-wrap` and has to
 *  be a `div`, since block elements come out of here. */
export function waFormat(text: string): ReactNode {
  return chunks(text).map((c, i) => (c.code
    ? <pre key={i} style={BLOCK}>{c.text}</pre>
    : <Fragment key={i}>{renderChunk(c.text)}</Fragment>));
}

/** The same text with every BLOCK structure flattened into one run.
 *
 *  For the places that only ever show an excerpt: A chat-list preview, a search
 *  snippet, the quoted message above a reply. Every one of them is `lineClamp`ed,
 *  and a clamp counts the lines of ONE element: A <ul>, <blockquote> or <pre>
 *  inside it is a box the clamp cannot reach into, so those surfaces skipped
 *  formatting entirely and showed `*asterisks*` raw instead.
 *
 *  Inline marks nest inside a clamp fine, so only the blocks give up their
 *  shape: The list marker and the quote bar go, the words stay, and the line
 *  breaks become spaces (the frame here does not keep them). A fenced block
 *  keeps its tint as inline code, which is the one block hint worth an excerpt. */
export function waFormatInline(text: string): ReactNode {
  const out: ReactNode[] = [];
  for (const c of chunks(text)) {
    if (c.code) {
      out.push(<code key={out.length} style={CODE}>{c.text}</code>);
      continue;
    }
    let first = true;   // the space goes BETWEEN lines. A chunk break already has its own
    for (const line of c.text.split("\n")) {
      const bare = line.replace(QUOTE, "").replace(BULLET, "").replace(NUMBER, "");
      if (!bare.trim()) continue;
      out.push(
        <Fragment key={out.length}>{!first && " "}{renderLine(bare, true)}</Fragment>);
      first = false;
    }
  }
  return out;
}

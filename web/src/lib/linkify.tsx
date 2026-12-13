import { Anchor } from "@mantine/core";
import type { ReactNode } from "react";

// Turn bare URLs inside message text into clickable links, leaving the rest as
// plain text. Matches http(s):// and bare www. links. A trailing sentence
// punctuation char (.,!?;:'") is left out of the link so "see https://x.com."
// doesn't swallow the period. Opens in a new tab; stops click propagation so it
// never triggers a card's keyboard cursor / navigation.
const URL_RE = /(https?:\/\/[^\s<>()]+[^\s<>().,!?;:'"]|www\.[^\s<>()]+[^\s<>().,!?;:'"])/gi;

export type Link = { start: number; end: number; raw: string };

/** Where the URLs in `text` are, as offsets into it. A caller that also parses
 *  the text needs the spans and not just the nodes: Inside a URL an underscore
 *  is part of the address and never an italic marker (see lib/waFormat). */
export function findLinks(text: string): Link[] {
  return [...text.matchAll(URL_RE)].map((m) => ({
    start: m.index ?? 0,
    end: (m.index ?? 0) + m[0].length,
    raw: m[0],
  }));
}

/** A matched URL as an href: A bare `www.` link needs a scheme to navigate. */
function linkUrl(raw: string): string {
  return raw.startsWith("http") ? raw : `https://${raw}`;
}

/** The one link in `text`, or null unless there is exactly one. What Enter on a
 *  message opens: With two links there is no obvious answer, so it does nothing
 *  rather than guessing (feedback #3, 2026-08-26). */
export function soleLink(text: string | null | undefined): string | null {
  const links = findLinks(text ?? "");
  return links.length === 1 ? linkUrl(links[0].raw) : null;
}

/** One URL as the anchor the app renders it with. */
export function linkNode(raw: string, key: number): ReactNode {
  return (
    <Anchor
      key={key}
      href={linkUrl(raw)}
      target="_blank"
      rel="noreferrer"
      onClick={(e) => e.stopPropagation()}
    >
      {raw}
    </Anchor>
  );
}

export function linkify(text: string): ReactNode {
  const links = findLinks(text);
  if (!links.length) return text;
  const nodes: ReactNode[] = [];
  let last = 0;
  links.forEach((l, i) => {
    if (l.start > last) nodes.push(text.slice(last, l.start));
    nodes.push(linkNode(l.raw, i));
    last = l.end;
  });
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

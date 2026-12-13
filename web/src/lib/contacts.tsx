// One place that turns WhatsApp ids into names, so the UI never shows a raw id.
//
// WhatsApp leaves three kinds of id in the data we render:
//   - @-mentions embedded in message text, as the mentioned user's bare id
//     (`@157300000003622`: A phone number or a LID),
//   - a `sender` that couldn't be resolved server-side and is itself a bare id,
//   - a chat we have to title before its own request has answered.
// The first two use the same identifier as contacts.jid_key and the third the
// full chat_id, and one map (GET /api/contacts, loaded once and cached for the
// session) carries both key spaces: See the endpoint for why they can't collide.
//
// Use `useText()` in any component that renders user content: `.body(s)` for
// message text/previews (mentions), `.name(s)` for a sender/participant field.
// Use `useChatName()` for a chat/drill-down header.
import { useQuery } from "@tanstack/react-query";
import { api, cleanBody } from "../api/client";
import { waFormatInline } from "./waFormat";

export type ContactNames = Record<string, string>;

/** The jid_key→name map, fetched once and cached indefinitely (it's static
 *  within a session). Empty object until it loads. Components re-render when it
 *  arrives because they subscribe to this query. */
export function useContactNames(): ContactNames {
  const { data } = useQuery({
    queryKey: ["contacts"],
    queryFn: api.contacts,
    staleTime: Infinity,
    gcTime: Infinity,
  });
  return data ?? {};
}

// A mention is `@` followed by a bare id. 5+ digits so we don't touch "@1" or
// ordinary "@handle" text.
const MENTION_RE = /@(\d{5,})/g;

/** Replace `@<id>` mention tokens with `@<name>` where the id is known. Leave
 *  unknown ids (and everything else) untouched. */
export function resolveMentions(
  text: string | null | undefined, names: ContactNames): string {
  if (!text) return "";
  return text.replace(MENTION_RE, (m, id) => (names[id] ? `@${names[id]}` : m));
}

/** Resolve a field that is itself a bare id (an unresolved sender) to a name.
 *  Pass anything already-named through unchanged. */
function resolveName(
  name: string | null | undefined, names: ContactNames): string {
  if (!name) return "";
  return names[name] ?? name;
}

/** A chat's display title. Prefers the name the chat's own request returned.
 *  While that is still in flight, falls back to the session name map: First the
 *  chat_id (any chat), then the bare id (a 1:1's contact). Without the fallback a
 *  drill-down paints the raw JID for as long as its request takes, for a chat
 *  whose name the list was showing a moment earlier. Raw id only as a last resort. */
export function useChatName(chatId: string, serverName?: string | null): string {
  const names = useContactNames();
  if (serverName) return serverName;
  const bare = chatId.split("@", 1)[0];
  return names[chatId] ?? names[bare] ?? decodeURIComponent(chatId);
}

/** Bound helpers for the current contacts map. `body` also runs cleanBody (the
 *  <br>→newline normalization every text surface already applied). `rich` is
 *  `body` with the WhatsApp markers rendered instead of left standing.
 *
 *  `rich` returns null rather than an empty run for empty text, so the
 *  `T.rich(x) || "media only"` fallbacks every preview uses still fire. */
export function useText() {
  const names = useContactNames();
  const body = (s: string | null | undefined) => cleanBody(resolveMentions(s, names));
  return {
    names,
    body,
    rich: (s: string | null | undefined) => {
      const t = body(s);
      return t ? waFormatInline(t) : null;
    },
    text: (s: string | null | undefined) => resolveMentions(s, names),
    name: (s: string | null | undefined) => resolveName(s, names),
  };
}

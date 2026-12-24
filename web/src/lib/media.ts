import { api, cleanBody, type MessageOut } from "../api/client";

export type MediaKind = "image" | "video" | "audio" | "file";

export type MediaState = {
  // Three reasons there may be nothing to render, in the order they win. The
  // backup described the media but never carried the file (WhatsApp purges old
  // attachments from the phone): Permanent, so the placeholder names what it
  // was; we purged it as past the retention window; or it's metadata-only so far
  // (WhatsApp Web) and the bytes are still coming.
  missing: boolean;
  removed: boolean;
  pending: boolean;
  servable: boolean;   // we have bytes and will serve them
  kind: MediaKind | null;  // what they are, once servable
};

/** The one reading of a message's media flags: Is there anything to show, and if
 *  so what. Shared so the inline placeholders (messageParts.MessageMedia) and the
 *  lightbox (MediaViewer) can't drift apart on which messages are viewable. */
export function mediaState(m: MessageOut): MediaState {
  const missing = m.is_media && m.media_missing;
  const removed = m.is_media && !missing && m.media_removed;
  const pending = m.is_media && !missing && !removed && m.media_pending;
  const servable = m.is_media && !missing && !removed && !pending;
  const mime = m.mime ?? "";
  const kind: MediaKind | null = !servable ? null
    : mime.startsWith("image/") ? "image"
    : mime.startsWith("video/") ? "video"
    : mime.startsWith("audio/") ? "audio"
    : "file";
  return { missing, removed, pending, servable, kind };
}

/** Where a message's bytes come from. Normally the server, by msg_id: Except
 *  for a picture pasted into the composer and not sent yet, which only exists in
 *  this browser (its msg_id is a placeholder the server would 404 on). */
export function mediaSrc(m: MessageOut): string {
  return m.local_url ?? api.mediaUrl(m.msg_id);
}

/** An image's alt text: What it shows and the text on it. The caption stands in
 *  for an image that has no description. */
export function imageAlt(m: MessageOut): string {
  if (!m.image_description) return cleanBody(m.body) || "image";
  return m.image_text
    ? `${m.image_description}\nText: ${m.image_text}`
    : m.image_description;
}

/** Start or stop the voice message `msgId`, and say whether there was one to
 *  act on. What Enter does on an audio row, the way it opens the lightbox on a
 *  picture (feedback #1): The player is a plain <audio controls>, so the keys
 *  that drive it are the browser's and only reachable by tabbing INTO it, which
 *  costs the j/k cursor its place.
 *
 *  Reached through the DOM rather than a ref registry, because the element is
 *  rendered by MessageMedia deep inside whichever frame the row uses, and the
 *  only thing both ends share is the msg_id. */
export function toggleAudio(msgId: number): boolean {
  const el = document.querySelector<HTMLAudioElement>(`audio[data-audio-msg="${msgId}"]`);
  if (!el) return false;
  if (el.paused) void el.play().catch(() => {});
  else el.pause();
  return true;
}

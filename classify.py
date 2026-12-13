#!/usr/bin/env python3
"""Decide what a raw ingest message IS: System event, media, or conversation.

Every source lands rows in the same `messages` table, but each describes a
message in its own vocabulary, and neither vocabulary is ours:

- The **iOS backup** (whatsapp-chat-exporter) passes through ChatStorage's raw
  ZMESSAGETYPE plus a `meta` bool. That bool is a *rendering* flag, not a
  classification: The exporter sets it only for events it can turn into a
  sentence, so ~40% of system events (2,723 of 6,686 on 2026-07-27) arrive as
  meta=0 and get threaded as if they were conversation. The sentence it does
  produce is wrong anyway: Every group event becomes "The group name changed
  to <a JID>", because the add/join payload lands in ZTEXT.
- The **bridge** (bridge/shape.go) emits its own coarse ints. It forwards
  conversation, media, revokes and edits, plus the attachment-less kinds it
  renders to text (location, contact card, poll, event, group invite). It DOES
  also relay group system events: They arrive as ordinary messages with no
  body, and match the iOS type-6 rows one-for-one, but it never labels them:
  they land here with no content and are classified as system by the fallback
  below. That is better than the exporter's version, which renders every one of
  them as "The group name changed to <a JID>".

The two int vocabularies overlap but disagree (iOS 2 = video, bridge 2 = ptt),
so `messages.message_type` is meaningless without `messages.source`. Keep the
int as raw provenance and classify here, once, for both paths.

Stdlib only, and importable on its own: ingest.py must keep running without
`uv sync`, and migrate.py replays this over existing rows.
"""
from __future__ import annotations

from typing import NamedTuple

SOURCE_IOS = "ios"
SOURCE_WA_WEB = "wa-web"

# --------------------------------------------------------------- iOS types --

# ChatStorage ZMESSAGETYPE values that are protocol/system events, never
# conversation: 6 = group/system notification, 10 = call, 14 = revoked
# ("Message deleted"). Counted against the whole corpus, 2026-07-27.
_IOS_SYSTEM_TYPES = frozenset({6, 10, 14})

# ZMESSAGETYPE values that carry an attachment, and the noun we render for it.
# Derived from the corpus's own mime distribution, not from the exporter's
# naming: Note 2 = video and 3 = audio, the opposite of what the bridge's
# coarse map means by those ints.
_IOS_MEDIA_KINDS = {
    1: "image", 2: "video", 3: "audio", 4: "contact", 8: "document",
    11: "video", 15: "sticker", 23: "video", 42: "image", 54: "video",
}

# ------------------------------------------------------------ bridge types --

# The bridge's own coarse ints (bridge/shape.go typeInt), which share this column
# with the iOS types above and deliberately do NOT mean the same things: 2 is a
# voice note here and a video there. Only consulted for wa-web rows, and only as
# a fallback: The bridge usually carries a mime, which is more precise (it maps
# both "image" and "sticker" to 1).
_WA_WEB_MEDIA_KINDS = {1: "image", 2: "audio", 3: "audio", 4: "video",
                      5: "document"}

_MIME_KINDS = (("image/", "image"), ("video/", "video"), ("audio/", "audio"))


class Classified(NamedTuple):
    """What the app reasons about, independent of which source wrote the row."""
    is_meta: bool        # protocol/system event, never threaded, never rendered
    is_media: bool       # the message carries an attachment
    media_kind: str | None   # our noun for it (image/video/audio/…), else None
    media_missing: bool  # media the source described but shipped no bytes for


_TEXT = Classified(is_meta=False, is_media=False, media_kind=None,
                   media_missing=False)
_SYSTEM = Classified(is_meta=True, is_media=False, media_kind=None,
                     media_missing=False)


def kind_from_mime(mime: str | None) -> str | None:
    """Best-effort attachment noun from a mime type (the bridge's rows carry a
    mime but no type we can read)."""
    if not mime:
        return None
    for prefix, kind in _MIME_KINDS:
        if mime.startswith(prefix):
            return kind
    return "contact" if mime == "text/x-vcard" else "document"


def has_body(text: str | None, caption: str | None) -> bool:
    """Is there anything to read?"""
    # Must stay in step with server.py's _BODY, which asks the same question of
    # a stored row.
    return bool((text or "").strip() or (caption or "").strip())


def classify(source: str, m: dict, body: bool, has_file: bool) -> Classified:
    """Classify one raw message.

    `has_file` is whether the source shipped actual media (the exporter's
    `media` bool): Kept separate from the result's `is_media` precisely because
    a message can be media *without* a file: WhatsApp purges old attachments
    from the phone, so the backup describes 6,766 images and 1,822 videos it has
    no bytes for. Those are real messages and must stay visible, as a
    placeholder: Dropping them was silently losing conversation.
    """
    if source != SOURCE_IOS:
        # The bridge already classified: It forwards only conversation, media and
        # revokes, and its type ints are its own. Trust its flags rather than
        # reading them as ZMESSAGETYPE. Media with no bytes yet is *pending*
        # (the download or the next backup brings them), not missing.
        if has_file:
            kind = (kind_from_mime(m.get("mime"))
                    or _WA_WEB_MEDIA_KINDS.get(m.get("message_type")))
            return Classified(False, True, kind, False)
        # No attachment and nothing to read is not conversation, whatever the
        # source's own flag says: Same fallback as the iOS branch below, and it
        # must apply here too or the bridge's protocol rows thread as messages.
        return _TEXT if body and not m.get("meta") else _SYSTEM

    mtype = m.get("message_type")
    if mtype in _IOS_SYSTEM_TYPES:
        return _SYSTEM
    kind = _IOS_MEDIA_KINDS.get(mtype)
    if has_file or kind:
        return Classified(False, True, kind or kind_from_mime(m.get("mime")),
                          not has_file)
    if body:
        return _TEXT
    # An unmapped type with no attachment and nothing to say: A protocol event we
    # don't have a name for. Call it system so the threader skips it: The app
    # can't render it either way, and a thread whose rows are all like this
    # opens as a blank page (the ghost threads _listed_sql now hides).
    return _SYSTEM

"""Where an outbound image's bytes live between the composer and the bridge.

Paste-to-send has two halves in two modules: server.py takes the upload and
queues it, api/ingest.py hands it to the bridge and cleans up on the ack, and
they have to agree on the filename and the mime whitelist, so both read them from
here rather than from each other (server imports the ingest router, so the
dependency can only run one way).

The bytes deliberately do NOT go in the archive DB: A few MB of BLOB per send in
the hot database is a real cost for something that lives for seconds. They also
never become the archived copy of the message. That copy arrives the ordinary
way, through the bridge's media PUT after the send lands, so a picture you sent
is stored and served exactly like one you received.
"""
from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from config import (
    SEND_OUTBOX_DIR, SEND_THUMB_PX, SEND_THUMB_QUALITY,
)

# What the composer may send, and the extension each gets in the outbox. A
# whitelist rather than "any image/*": Every entry here is something WhatsApp
# accepts as an ImageMessage.
IMAGE_MIMES = {
    "image/jpeg": ".jpg", "image/png": ".png",
    "image/webp": ".webp", "image/gif": ".gif",
}


def outbox_path(action_id: str, mime: str) -> Path:
    """Where one queued image's bytes live. Named by action_id, which the client
    mints as a UUID and the queue has already accepted as a primary key, but it
    does become a filename, so it is checked here rather than trusted."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", action_id):
        raise ValueError(f"unsafe action_id: {action_id!r}")
    return SEND_OUTBOX_DIR / f"{action_id}{IMAGE_MIMES.get(mime, '.bin')}"


def jpeg_thumbnail(raw: Path) -> bytes:
    """The small JPEG WhatsApp ships inside an image message, so the recipient
    sees something before the download finishes.

    Built on this side rather than in the bridge: The server already has PIL, and
    Go's standard library has no resampling worth adding a dependency for. Best
    effort: An image message without one is valid, just blank until it
    downloads, so no failure here is worth refusing a send over."""
    try:
        from PIL import Image, ImageOps
        with Image.open(raw) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((SEND_THUMB_PX, SEND_THUMB_PX))
            buf = BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=SEND_THUMB_QUALITY)
            return buf.getvalue()
    except Exception:
        return b""

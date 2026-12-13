#!/usr/bin/env python3
"""Web Push: Notifications for a browser that is not running the app.

The in-page notifications (web/src/lib/useNotify.ts) are drawn by a live page, so
they need a tab that is open and executing. On iOS a home-screen web app is
suspended the moment it leaves the foreground, which means that path can never
fire on a phone. That is the whole reason this module exists: Here the SERVER
sends, the browser's own push service holds the message, and the service worker
wakes up to draw it (web/public/sw.js).

Keys: Web Push proves who the sender is with a VAPID keypair. The public half is
handed to the browser at subscribe time and pins every later push to us. The
private half is generated on first use and kept beside the DB (mode 0600), so a
deployment needs no key ceremony. It must then STAY put: Minting a new one
silently invalidates every subscription already handed out.

Rows live in push_subscriptions, one per browser per device, because that is what
a subscription addresses. server.py owns what is worth sending. This module only
holds the key and moves the bytes.

Print the public key (to check what a browser was handed):
    uv run push.py
"""
from __future__ import annotations

import base64
import json
import logging
import os

from config import VAPID_KEY_PATH, VAPID_PRIVATE_KEY, VAPID_SUBJECT

logger = logging.getLogger("push")

# How long a push service holds a message the device hasn't collected. A phone
# that was off overnight should still say what came in. Past a day it is history
# rather than news.
_TTL_S = 24 * 3600

# Give up on one send well inside the ingest path that triggered it. A push
# service that is this slow is having an outage, and the next message retries.
_TIMEOUT_S = 10.0

_keys: tuple[str, str] | None = None


def _b64(raw: bytes) -> str:
    """base64url without padding: The encoding every Web Push field uses."""
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _public_of(private_b64: str) -> str:
    """The public key a browser needs as `applicationServerKey`: The raw
    uncompressed P-256 point, not the DER/PEM wrapper py_vapid stores."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from py_vapid import Vapid

    v = Vapid.from_string(private_key=private_b64)
    return _b64(v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def _mint() -> str:
    from py_vapid import Vapid

    v = Vapid()
    v.generate_keys()
    return _b64(v.private_key.private_numbers().private_value.to_bytes(32, "big"))


def _stored_key() -> str:
    """The persisted private key, generating it the first time. Empty string when
    the key can't be kept: That disables push instead of minting a fresh key on
    every restart, which would break every subscription without saying so."""
    try:
        if VAPID_KEY_PATH.exists():
            return json.loads(VAPID_KEY_PATH.read_text())["private"]
    except Exception:
        logger.exception("unreadable VAPID key at %s", VAPID_KEY_PATH)
        return ""
    try:
        priv = _mint()
        VAPID_KEY_PATH.write_text(
            json.dumps({"private": priv, "public": _public_of(priv)}, indent=2))
        # It is a credential sitting in the state dir next to the DB and the
        # backups, so narrow it after writing (touch(mode=) only applies on create).
        os.chmod(VAPID_KEY_PATH, 0o600)
        logger.info("minted a VAPID keypair at %s", VAPID_KEY_PATH)
        return priv
    except OSError:
        logger.exception("cannot persist a VAPID key at %s", VAPID_KEY_PATH)
        return ""


def keys() -> tuple[str, str] | None:
    """(private, public), both base64url. None when push is unavailable."""
    global _keys
    if _keys is None:
        priv = VAPID_PRIVATE_KEY or _stored_key()
        if not priv:
            return None
        _keys = (priv, _public_of(priv))
    return _keys


def public_key() -> str | None:
    """What the browser subscribes with, or None when push is unavailable."""
    k = keys()
    return k[1] if k else None


async def send(subscription: dict, payload: dict) -> str:
    """Deliver `payload` to one browser.

    Returns "ok", "gone" (that browser unsubscribed or was reinstalled, so the
    row should go), or "error" (transient: The next message retries). Never
    raises: A push is a courtesy, and nothing upstream should fail over one."""
    from pywebpush import WebPushException, webpush_async

    k = keys()
    if k is None:
        return "error"
    try:
        await webpush_async(
            subscription_info=subscription,
            data=json.dumps(payload),
            vapid_private_key=k[0],
            # A fresh dict per call: webpush_async writes `aud` and `exp` into it.
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=_TTL_S,
            timeout=_TIMEOUT_S,
        )
        return "ok"
    except WebPushException as e:
        status = getattr(e.response, "status", None)
        if status in (404, 410):
            return "gone"
        logger.warning("push rejected (%s): %s", status, e)
        return "error"
    except Exception:
        logger.exception("push send failed")
        return "error"


if __name__ == "__main__":
    print(public_key() or "(push unavailable: no VAPID key)")

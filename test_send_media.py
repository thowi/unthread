#!/usr/bin/env python3
"""Paste-to-send: The server's two halves of an outbound image.

server.enqueue_send_media takes the upload and queues it. api/ingest hands the
bytes to the bridge and clears them on the ack. The bytes live on disk, outside
the archive DB, which makes their lifetime the thing worth pinning: A file that
outlives its send accumulates forever, and one that dies too early makes the
bridge resend nothing.

    uv run --with pytest pytest test_send_media.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest
from io import BytesIO
from unittest import mock

from fastapi.testclient import TestClient

import server
from api import ingest
from config import SEND_IMAGE_MAX_BYTES, SEND_OUTBOX_DIR

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "flats@g.us"
TOKEN = "test-bridge-token"


def a_png(px: int = 8) -> bytes:
    """A real PNG, so the thumbnail step has something PIL can actually open."""
    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (px, px), (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


class SendMediaTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        for t in ("wa_send_queue", "messages", "chats"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, in_scope) VALUES (?, 'Flats', 0)",
            (CHAT,))
        self.conn.commit()
        for f in SEND_OUTBOX_DIR.glob("*"):
            f.unlink()
        # The bridge path has its own token. The suite never sets one.
        self.addCleanup(setattr, ingest, "UNTHREAD_INGEST_TOKEN",
                        ingest.UNTHREAD_INGEST_TOKEN)
        ingest.UNTHREAD_INGEST_TOKEN = TOKEN
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def post(self, action_id="act-1", data=None, mime="image/png", caption="",
             target=None):
        form = {"action_id": action_id, "caption": caption}
        if target is not None:
            form["target_msg_id"] = str(target)
        return self.client.post(
            f"/api/chats/{CHAT}/send-media",
            data=form,
            files={"file": ("shot.png", data if data is not None else a_png(), mime)})

    def pending(self):
        r = self.client.get(
            "/api/ingest/wa-web/send/pending",
            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        return r.json()["actions"]

    def ack(self, action_id, result="sent", detail="WAID1"):
        return self.client.post(
            "/api/ingest/wa-web/send/ack",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"acks": [{"action_id": action_id, "result": result,
                            "detail": detail}]})

    def row(self, action_id="act-1"):
        return self.conn.execute(
            "SELECT kind, body, media_path, media_mime, status, target_stanza_id "
            "FROM wa_send_queue WHERE action_id = ?", (action_id,)).fetchone()


class TestQueueing(SendMediaTest):
    def test_an_upload_queues_an_image_and_parks_its_bytes(self):
        png = a_png()
        r = self.post(caption="on the way", data=png)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kind"], "image")

        kind, body, media_path, media_mime, status, _ = self.row()
        self.assertEqual((kind, body, media_mime, status),
                         ("image", "on the way", "image/png", "pending"))
        self.assertEqual((SEND_OUTBOX_DIR / media_path).read_bytes(), png)

    def test_a_multiline_caption_is_stored_with_plain_newlines(self):
        """Multipart normalises text fields to CRLF, so a two-line caption
        arrives as \r\n. It has to be queued as \n: The caption WhatsApp echoes
        back is compared against the optimistic bubble's own text, and a stray
        \r made every multi-line picture render twice for two minutes."""
        self.assertEqual(self.post(caption="line one\r\nline two").status_code, 200)
        self.assertEqual(self.row()[1], "line one\nline two")

    def test_a_lone_carriage_return_is_a_newline_too(self):
        self.assertEqual(self.post(caption="line one\rline two").status_code, 200)
        self.assertEqual(self.row()[1], "line one\nline two")

    def test_a_picture_with_no_caption_is_still_a_message(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.row()[1], "")

    def test_the_same_action_id_queues_once(self):
        """The client mints one per send and retries with it, so a flaky
        connection must not put the picture in the chat twice."""
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 200)
        n = self.conn.execute("SELECT COUNT(*) FROM wa_send_queue").fetchone()[0]
        self.assertEqual(n, 1)

    def race(self, status):
        """Post act-1 while its first try lands in `status` mid-request."""
        resolve = server._mention_jids

        async def first_try_lands(db, chat_id, body):
            # Its own connection: The server runs this on another thread.
            with sqlite3.connect(DB) as conn:
                conn.execute(
                    "INSERT INTO wa_send_queue (action_id, chat_id, kind, body, "
                    "media_path, media_mime, status) "
                    "VALUES ('act-1', ?, 'image', 'first', 'act-1.png', "
                    "'image/png', ?)", (CHAT, status))
            conn.close()
            return await resolve(db, chat_id, body)

        with mock.patch.object(server, "_mention_jids", first_try_lands):
            r = self.post(caption="retry")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["body"], r.json()["status"]),
                         ("first", status))

    def test_a_retry_racing_a_waiting_first_try_keeps_its_bytes(self):
        """Both tries write the same file, and the bridge still needs it."""
        self.race("pending")
        self.assertTrue((SEND_OUTBOX_DIR / "act-1.png").exists())

    def test_a_retry_racing_a_sent_first_try_leaves_no_file(self):
        """The ack deleted the first copy. Nothing would ever drain this one."""
        self.race("sent")
        self.assertEqual(list(SEND_OUTBOX_DIR.glob("act-1*")), [])

    def test_only_image_types_are_taken(self):
        r = self.post(data=b"%PDF-1.4", mime="application/pdf")
        self.assertEqual(r.status_code, 415)
        self.assertIsNone(self.row())

    def test_an_oversize_image_is_refused_and_leaves_nothing_behind(self):
        """Streamed to disk, so the refusal has to clean up after itself: The
        rejected bytes are already partly written when the cap trips."""
        r = self.post(data=b"0" * (SEND_IMAGE_MAX_BYTES + 1))
        self.assertEqual(r.status_code, 413)
        self.assertIsNone(self.row())
        self.assertEqual(list(SEND_OUTBOX_DIR.glob("act-1*")), [])


class TestReplyTarget(SendMediaTest):
    def add_msg(self, msg_id, stanza_id):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, from_me, ts, text, is_meta, "
            "stanza_id, content_hash) VALUES (?, ?, 0, 100, 'hi', 0, ?, ?)",
            (msg_id, CHAT, stanza_id, f"h{msg_id}"))
        self.conn.commit()

    def test_a_target_with_a_wire_id_becomes_a_quote(self):
        self.add_msg(1, "STANZA1")
        self.assertEqual(self.post(target=1).status_code, 200)
        self.assertEqual(self.row()[5], "STANZA1")

    def test_a_target_without_one_still_sends_the_picture(self):
        """/send's fallback is to inline the quote as text. An image has no text
        to prepend it to, so the decoration goes and the picture still does."""
        self.add_msg(1, None)
        self.assertEqual(self.post(target=1).status_code, 200)
        self.assertIsNone(self.row()[5])

    def test_a_target_in_another_chat_is_refused(self):
        self.assertEqual(self.post(target=999).status_code, 404)


class TestHandOffToTheBridge(SendMediaTest):
    def test_pending_carries_the_mime_and_a_thumbnail_but_not_the_bytes(self):
        """The bridge re-polls this every few seconds. The picture is fetched
        once, separately. Only the few-KB preview WhatsApp wants inside the
        message rides along."""
        self.assertEqual(self.post().status_code, 200)
        [action] = self.pending()
        self.assertEqual(action["kind"], "image")
        self.assertEqual(action["media_mime"], "image/png")
        self.assertTrue(action["thumbnail_b64"])
        self.assertNotIn("media_path", action)

    def test_the_bridge_can_fetch_the_bytes_it_will_upload(self):
        png = a_png()
        self.assertEqual(self.post(data=png).status_code, 200)
        r = self.client.get(
            "/api/ingest/wa-web/send/media/act-1",
            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, png)

    def test_the_bytes_need_the_bridge_token(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(
            self.client.get("/api/ingest/wa-web/send/media/act-1").status_code, 401)


class TestLifetime(SendMediaTest):
    def test_a_sent_picture_stops_being_downloadable(self):
        """The row stays as the audit trail. The blob goes. Nothing else ever
        visits the outbox, so if the ack doesn't clear it nothing will."""
        self.assertEqual(self.post().status_code, 200)
        path = SEND_OUTBOX_DIR / self.row()[2]
        self.assertEqual(self.ack("act-1").status_code, 200)

        self.assertFalse(path.exists())
        self.assertEqual(self.row()[4], "sent")
        r = self.client.get(
            "/api/ingest/wa-web/send/media/act-1",
            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 404)

    def test_a_failed_send_keeps_its_bytes_for_the_retry(self):
        self.assertEqual(self.post().status_code, 200)
        path = SEND_OUTBOX_DIR / self.row()[2]
        self.assertEqual(self.ack("act-1", "error", "no route").status_code, 200)

        self.assertTrue(path.exists())
        self.assertEqual(self.row()[4], "pending")

    def test_a_send_that_gives_up_lets_its_bytes_go_too(self):
        from api.ingest import WA_SEND_MAX_ATTEMPTS
        self.assertEqual(self.post().status_code, 200)
        path = SEND_OUTBOX_DIR / self.row()[2]
        for _ in range(WA_SEND_MAX_ATTEMPTS):
            self.assertEqual(self.ack("act-1", "error", "nope").status_code, 200)

        self.assertEqual(self.row()[4], "gave_up")
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()

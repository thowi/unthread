#!/usr/bin/env python3
"""One photo, one message (feedback #41): The HD upload replaces the first
photo's bytes, and migrate.py merges the copies stored before the fix.

    uv run --with pytest pytest test_media_copies.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest
from io import BytesIO
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

import migrate
import server
from api import ingest
from config import MEDIA_CACHE_DIR

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "copies@g.us"
TOKEN = "test-bridge-token"
TS = 1798126990                     # 2026-12-24, inside migrate._MEDIA_COPIES


def a_jpeg(px: int) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (px, px), (10, 120, 200)).save(buf, "JPEG")
    return buf.getvalue()


class MediaCopiesTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO chats (chat_id, name, in_scope) "
                          "VALUES (?, 'Copies', 0)", (CHAT,))
        self.conn.commit()
        self.addCleanup(self.clear)

    def clear(self):
        self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        self.conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        self.conn.commit()

    def message(self, msg_id, ts=TS, caption="Look", kind="image", cached=True):
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_media, "
            "media_kind, mime, caption, source) VALUES (?,?,?,0,?,1,?,?,?,'wa-web')",
            (msg_id, CHAT, f"K{msg_id}", ts, kind,
             "image/jpeg" if kind == "image" else "video/mp4", caption))
        if cached:
            self.conn.execute(
                "INSERT INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
                "VALUES (?,?,?,'image/webp',1)", (msg_id, kind, f"{msg_id}.webp"))
        self.conn.commit()

    def left(self) -> dict:
        return dict(self.conn.execute(
            "SELECT m.msg_id, mc.rel_path FROM messages m "
            "LEFT JOIN media_cache mc USING (msg_id) WHERE m.chat_id = ?", (CHAT,)))

    def test_an_hd_copy_leaves_its_bytes_to_the_first_photo(self):
        self.message(-1)
        self.message(-2, TS + 1)
        self.assertEqual(migrate._merge_media_copies(self.conn), 1)
        self.assertEqual(self.left(), {-1: "-2.webp"})
        self.assertEqual(migrate._merge_media_copies(self.conn), 0)

    def test_a_copy_without_bytes_leaves_the_first_photo_alone(self):
        self.message(-1)
        self.message(-2, cached=False)
        migrate._merge_media_copies(self.conn)
        self.assertEqual(self.left(), {-1: "-1.webp"})

    def test_a_live_photo_keeps_the_photo(self):
        self.message(-1, TS + 1)
        self.message(-2, kind="video")
        migrate._merge_media_copies(self.conn)
        self.assertEqual(self.left(), {-1: "-1.webp"})

    def test_other_photos_stay(self):
        self.message(-1, caption=None)
        self.message(-2, caption=None)          # an album
        self.message(-3, caption="One")
        self.message(-4, caption="Two")
        self.message(-5, TS + 60, caption="Two")
        self.assertEqual(migrate._merge_media_copies(self.conn), 0)
        self.assertEqual(len(self.left()), 5)

    def test_an_upload_replaces_bytes_only_when_told_to(self):
        self.message(-1, cached=False)
        for p in (mock.patch.object(ingest, "UNTHREAD_INGEST_TOKEN", TOKEN),
                  mock.patch.object(ingest, "_read_new_media")):
            p.start()
            self.addCleanup(p.stop)

        def put(px, replace):
            r = client.put("/api/ingest/wa-web/media", content=a_jpeg(px), headers={
                "Authorization": f"Bearer {TOKEN}", "X-Wa-Chat-Id": CHAT,
                "X-Wa-From-Me": "0", "X-Wa-Key-Id": "K-1",
                "X-Wa-Mime": "image/jpeg", "X-Wa-Replace": replace})
            self.assertEqual(r.status_code, 200, r.text)
            with Image.open(MEDIA_CACHE_DIR / "-1.webp") as im:
                return r.json()["status"], im.width

        with TestClient(server.app) as client:
            self.assertEqual(put(40, "0"), ("stored", 40))
            self.assertEqual(put(80, "0"), ("skipped", 40))
            self.assertEqual(put(80, "1"), ("stored", 80))

    def test_a_message_carries_its_image_description(self):
        self.message(-1)
        self.conn.execute(
            "INSERT INTO image_descriptions (msg_id, image_sha256, description, text) "
            "VALUES (-1, 'x', 'A flyer', 'Free entry')")
        self.conn.commit()
        with TestClient(server.app) as client:
            m = client.get(f"/api/chats/{CHAT}/messages").json()["messages"][0]
        self.assertEqual((m["image_description"], m["image_text"]), ("A flyer", "Free entry"))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Which attachments /api/media serves inline, and the headers on every one.

A contact picks the mime of a document they send. Served inline on the app
origin, `text/html` or an SVG runs the sender's script with the operator's
session. So only media the browser can't run renders inline, the rest downloads.

    uv run --with pytest pytest test_media_headers.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient

import server
from config import MEDIA_CACHE_DIR

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy
MSG_ID = 990001


class MediaHeadersTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(DB)
        self.addCleanup(self.conn.close)
        MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (MEDIA_CACHE_DIR / "hdr-test.bin").write_bytes(b"<script>alert(1)</script>")
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()   # runs lifespan: Opens the shared connection
        self.addCleanup(self.client.__exit__, None, None, None)

    def get(self, mime: str):
        self.conn.execute(
            "INSERT OR REPLACE INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
            "VALUES (?, 'file', 'hdr-test.bin', ?, 25)", (MSG_ID, mime))
        self.conn.commit()
        r = self.client.get(f"/api/media/{MSG_ID}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", r.headers["content-security-policy"])
        return r

    def test_runnable_types_download(self):
        for mime in ("text/html", "image/svg+xml", "audio/ogg, text/html"):
            with self.subTest(mime=mime):
                r = self.get(mime)
                self.assertEqual(r.headers.get("content-disposition"), "attachment")

    def test_media_renders_inline(self):
        for mime, served in (("image/webp", "image/webp"), ("video/mp4", "video/mp4"),
                             ("audio/ogg; codecs=opus", "audio/ogg")):
            with self.subTest(mime=mime):
                r = self.get(mime)
                self.assertNotIn("content-disposition", r.headers)
                self.assertEqual(r.headers["content-type"], served)


if __name__ == "__main__":
    unittest.main()

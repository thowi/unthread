#!/usr/bin/env python3
"""Which responses get gzipped, and which must not (server.py `_SelectiveGZip`).

The two exclusions are the whole point of the wrapper, and both fail SILENTLY if
they regress: A gzipped SSE stream still returns 200 while never delivering an
event, and gzipped media still renders while burning CPU on every byte. So the
tests that matter here are the negative ones.

    uv run --with pytest pytest test_compression.py
"""
from __future__ import annotations

import os
import sqlite3
import unittest

from fastapi.testclient import TestClient
from starlette.middleware import gzip as gzip_mw

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

GZIP = {"Accept-Encoding": "gzip"}


class CompressionTest(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        conn.execute("DELETE FROM contacts")
        # Enough rows to clear minimum_size: One contact is well under it, and an
        # uncompressed response below the floor is correct, not a regression.
        conn.executemany(
            "INSERT INTO contacts (jid_key, name) VALUES (?, ?)",
            [(f"4917{i:07d}", f"Test Person Number {i}") for i in range(500)])
        conn.commit()
        # TestClient does not decompress, so response.content is the wire bytes.
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()   # runs lifespan: Opens the shared connection
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_json_is_compressed(self):
        r = self.client.get("/api/contacts", headers=GZIP)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("content-encoding"), "gzip")
        self.assertIn("Accept-Encoding", r.headers.get("vary", ""))

    def test_media_is_not_compressed(self):
        """Already-compressed bytes: Gzip costs event-loop CPU and saves nothing.

        A 404 exercises the same middleware path as a hit (the wrapper decides on
        the URL, before the route runs) without needing a file on disk."""
        r = self.client.get("/api/media/999999", headers=GZIP)
        self.assertNotIn("content-encoding", r.headers)

    def test_starlette_still_excludes_sse(self):
        """We rely on Starlette to skip text/event-stream rather than excluding
        /api/events ourselves. Pin that, because an upgrade that dropped it would
        buffer the stream and kill live push with no error anywhere: The endpoint
        would still return 200 and simply never deliver an event.

        Asserted against the constant, not by driving the stream: /api/events runs
        until the client disconnects, which under TestClient it never does."""
        self.assertIn("text/event-stream", gzip_mw.DEFAULT_EXCLUDED_CONTENT_TYPES)

    def test_identity_when_client_cannot_gzip(self):
        r = self.client.get("/api/contacts", headers={"Accept-Encoding": "identity"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("content-encoding", r.headers)


if __name__ == "__main__":
    unittest.main()

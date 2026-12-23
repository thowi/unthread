#!/usr/bin/env python3
"""Which images are described, what is stored, and what the splitter reads.

    uv run --with pytest pytest test_describe_images.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import describe_images as I
import disentangle
import server
import transcribe_voice as T
from test_transcribe_voice import FakeClient, FakeResp

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy
CHAT = "images@s.whatsapp.net"


def _answer(depicts, text=""):
    return FakeResp(json.dumps({"depicts": depicts, "text": text}))


class DescribeImages(unittest.TestCase):
    """Messages -801 (newest), -802 and -803 hold an image, -804 a voice note."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.media = Path(tmp.name)
        patch = mock.patch.object(T, "MEDIA_CACHE_DIR", self.media)
        patch.start()
        self.addCleanup(patch.stop)
        self.conn = sqlite3.connect(DB)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(self.conn.close)
        self.addCleanup(self._clear)
        self._clear()
        self.conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'Images')", (CHAT,))
        for msg_id, kind in ((-801, "image"), (-802, "image"), (-803, "image"),
                             (-804, "audio")):
            self.conn.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_media, "
                "media_kind, is_meta, source) VALUES (?,?,?,0,?,1,?,0,'wa-web')",
                (msg_id, CHAT, f"ki{-msg_id}", time.time() + msg_id, kind))
            (self.media / f"{msg_id}.webp").write_bytes(f"bytes {msg_id}".encode())
            self.conn.execute(
                "INSERT INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
                "VALUES (?,?,?,'image/webp',9)", (msg_id, kind, f"{msg_id}.webp"))
        self.conn.commit()

    def _clear(self):
        self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        self.conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        self.conn.commit()

    def run_with(self, ids, *responses):
        client = FakeClient(*responses)
        with mock.patch.object(I.llm_provider, "make_client", return_value=client):
            return I.run(self.conn, ids), client

    def row(self, msg_id):
        return self.conn.execute("SELECT description, text, failed FROM image_descriptions "
                                 "WHERE msg_id = ?", (msg_id,)).fetchone()

    def test_only_recent_images_with_bytes_are_candidates(self):
        self.conn.execute("UPDATE messages SET ts = ts - ? WHERE msg_id = -802",
                          ((I.IMAGE_MAX_AGE_DAYS + 1) * 86400,))
        self.conn.execute("DELETE FROM media_cache WHERE msg_id = -803")
        self.assertEqual(I.candidates(self.conn, 20), [-801])

    def test_a_described_or_refused_image_is_not_offered_again(self):
        self.run_with([-801], _answer("A table"))
        self.run_with([-802], FakeResp("", finish="SAFETY"))
        self.assertEqual(self.row(-801), ("A table", None, None))
        self.assertEqual(self.row(-802), (None, None, "SAFETY"))
        self.assertEqual(I.candidates(self.conn, 20), [-803])

    def test_an_outage_leaves_the_image_for_the_next_pass(self):
        with mock.patch.object(I, "describe_one", return_value={"failed": "RETRIES"}):
            result, _ = self.run_with([-801])
        self.assertEqual(result, (0, 0))
        self.assertIn(-801, I.candidates(self.conn, 20))

    def test_the_same_image_is_bought_once(self):
        (self.media / "-802.webp").write_bytes((self.media / "-801.webp").read_bytes())
        self.run_with([-801], _answer("A flyer", "Free entry"))
        _, client = self.run_with([-802])
        self.assertEqual(client.calls, [])
        self.assertEqual(self.row(-802), ("A flyer", "Free entry", None))

    def test_the_splitter_reads_the_description_unless_there_is_a_caption(self):
        self.run_with([-801], _answer("A flyer", "Free entry"))
        self.run_with([-802], _answer("A table"))
        self.conn.execute("UPDATE messages SET caption = 'Look' WHERE msg_id = -802")
        bodies = dict(self.conn.execute(
            f"SELECT m.msg_id, {disentangle._BODY} FROM messages m WHERE m.chat_id = ?",
            (CHAT,)))
        self.assertEqual(bodies[-801], '[image: A flyer Text: "Free entry"]')
        self.assertEqual(bodies[-802], "Look")
        self.assertEqual(bodies[-803], "[media]")

    def test_the_arrival_pass_describes_images_without_any_voice_note(self):
        self.conn.execute("DELETE FROM messages WHERE msg_id = -804")
        self.conn.commit()
        client = FakeClient(*[_answer("A table")] * 3)
        with mock.patch.object(I.llm_provider, "make_client", return_value=client):
            self.assertEqual(server._read_media_sync(), 0)
        self.assertEqual(self.row(-803), ("A table", None, None))


if __name__ == "__main__":
    unittest.main()

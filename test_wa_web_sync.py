#!/usr/bin/env python3
"""The bridge's sync endpoint (POST /api/ingest/wa-web) re-threads only what changed.

The bridge re-sends its whole buffer after a timeout or a 409. Each re-send used
to re-thread and refine every chat in it, which kept a pipeline running nonstop
and held the DB write lock (2026-11-15). The pipeline subprocesses are mocked:
What is under test is which of them run, and for which chats.

    uv run pytest test_wa_web_sync.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import ingest as ingest_py
import server
import api.ingest as ingest

CHAT = "sync@g.us"
OTHER = "other@g.us"
TOKEN = "test-wa-web-token"


def _payload(*chat_ids: str) -> dict:
    return {"chats": {cid: {"name": cid, "type": "group", "messages": {
        "k1": {"key_id": f"3EB0{cid[:4].upper()}0001", "from_me": False,
               "sender": "Alice", "timestamp": 1000, "data": "hi"}}}
        for cid in chat_ids}}


class ChangedOutTest(unittest.TestCase):
    """ingest.py --changed-out names the chats whose rows changed."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="unthread-test-")
        self.db = os.path.join(tmp, "t.db")
        self.src = os.path.join(tmp, "src")
        self.out = os.path.join(tmp, "changed.out")
        os.mkdir(self.src)
        with open(os.path.join(self.src, "result.json"), "w") as f:
            json.dump(_payload(CHAT, OTHER)["chats"], f)

    def run_ingest(self) -> list[str]:
        argv = ["ingest.py", "--source", self.src, "--db", self.db,
                "--source-type", "wa-web", "--changed-out", self.out]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(ingest_py.main(), 0)
        with open(self.out) as f:
            return json.load(f)

    def test_new_rows_name_their_chats(self):
        self.assertEqual(self.run_ingest(), sorted([CHAT, OTHER]))

    def test_a_resent_payload_changes_nothing(self):
        self.run_ingest()
        self.assertEqual(self.run_ingest(), [])


class SyncEndpointTest(unittest.TestCase):
    def setUp(self):
        state = Path(tempfile.mkdtemp(prefix="unthread-test-"))
        for name, value in (("UNTHREAD_INGEST_TOKEN", TOKEN),
                            ("INGEST_STATE_DIR", state),
                            ("_LOCK_PATH", state / "pipeline.lock")):
            self.addCleanup(setattr, ingest, name, getattr(ingest, name))
            setattr(ingest, name, value)
        conn = sqlite3.connect(os.environ["UNTHREAD_DB"])
        conn.execute("DELETE FROM chats WHERE chat_id IN (?, ?)", (CHAT, OTHER))
        conn.commit()
        conn.close()
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def wait_for_worker(self):
        deadline = time.monotonic() + 5
        while ingest._thread_task and not ingest._thread_task.done():
            self.assertLess(time.monotonic(), deadline, "worker never finished")
            time.sleep(0.01)

    def post(self, body: dict):
        r = self.client.post("/api/ingest/wa-web", json=body,
                             headers={"authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def mock_runs(self, changed: list[str]):
        """Mock the three pipeline runs, ingest reporting `changed`."""
        runs = {
            "_run_wa_web_ingest": mock.AsyncMock(return_value=(0, "", changed)),
            "_run_wa_web_thread": mock.AsyncMock(return_value=(0, "")),
            "_run_refine_scoped": mock.AsyncMock(return_value=(0, "")),
        }
        for name, m in runs.items():
            p = mock.patch.object(ingest, name, m)
            p.start()
            self.addCleanup(p.stop)
        return runs

    def test_a_resent_payload_runs_no_thread_or_refine(self):
        runs = self.mock_runs(changed=[])
        self.post(_payload(CHAT, OTHER))
        runs["_run_wa_web_ingest"].assert_awaited_once()
        runs["_run_wa_web_thread"].assert_not_awaited()
        runs["_run_refine_scoped"].assert_not_awaited()

    def test_an_announce_flip_still_rescopes(self):
        runs = self.mock_runs(changed=[])
        conn = sqlite3.connect(os.environ["UNTHREAD_DB"])
        conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'S')", (CHAT,))
        conn.commit()
        conn.close()
        scope = mock.AsyncMock(return_value=(0, ""))
        with mock.patch.object(ingest, "_run_scope", scope):
            self.post({**_payload(CHAT), "groups": {
                CHAT: {"name": CHAT, "announce": True}}})
        scope.assert_awaited_once()
        runs["_run_wa_web_thread"].assert_not_awaited()

    def test_only_changed_chats_are_rethreaded(self):
        runs = self.mock_runs(changed=[CHAT])
        self.post(_payload(CHAT, OTHER))
        self.wait_for_worker()
        runs["_run_wa_web_thread"].assert_awaited_once_with([CHAT])
        runs["_run_refine_scoped"].assert_awaited_once_with([CHAT])

    def test_the_answer_does_not_wait_for_the_refine(self):
        runs = self.mock_runs(changed=[CHAT])
        release = threading.Event()

        async def slow_refine(chat_ids):
            while not release.is_set():
                await asyncio.sleep(0.01)
            return 0, ""
        runs["_run_refine_scoped"].side_effect = slow_refine
        self.addCleanup(self.wait_for_worker)
        self.addCleanup(release.set)
        self.assertTrue(self.post(_payload(CHAT))["committed"])
        self.assertFalse(ingest._thread_task.done())

    def test_a_busy_pipeline_answers_409_and_writes_nothing(self):
        self.mock_runs(changed=[CHAT])
        lock_fd = ingest._acquire_pipeline_lock()
        self.addCleanup(os.close, lock_fd)
        r = self.client.post(
            "/api/ingest/wa-web", headers={"authorization": f"Bearer {TOKEN}"},
            json={**_payload(CHAT), "contacts": [
                {"jid": "41000000409@s.whatsapp.net", "name": "Busy"}]})
        self.assertEqual(r.status_code, 409)
        conn = sqlite3.connect(os.environ["UNTHREAD_DB"])
        self.addCleanup(conn.close)
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM contacts WHERE jid_key = '41000000409'").fetchone())


class ThreadWorkerTest(unittest.TestCase):
    """One background run at a time, and chats queued meanwhile share the next."""

    def setUp(self):
        state = Path(tempfile.mkdtemp(prefix="unthread-test-"))
        for name, value in (("INGEST_STATE_DIR", state),
                            ("_LOCK_PATH", state / "pipeline.lock"),
                            ("_thread_task", None)):
            self.addCleanup(setattr, ingest, name, getattr(ingest, name))
            setattr(ingest, name, value)
        self.app = SimpleNamespace(state=SimpleNamespace())
        self.calls: list[list[str]] = []
        self.running = 0
        self.max_running = 0
        p = mock.patch.object(ingest, "_run_refine_scoped",
                              mock.AsyncMock(return_value=(0, "")))
        p.start()
        self.addCleanup(p.stop)

    async def fake_thread(self, chat_ids):
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.calls.append(chat_ids)
        await asyncio.sleep(0.05)
        self.running -= 1
        if chat_ids == ["boom@g.us"]:
            raise RuntimeError("thread.py crashed")
        return 0, ""

    def run_queue(self, *batches: list[str]):
        async def go():
            for batch in batches:
                ingest._queue_threading(self.app, batch)
                await asyncio.sleep(0.01)   # the first run is under way
            await ingest._thread_task
        with mock.patch.object(ingest, "_run_wa_web_thread", self.fake_thread):
            asyncio.run(go())

    def test_chats_queued_during_a_run_coalesce_into_the_next(self):
        self.run_queue(["a@g.us"], ["b@g.us"], ["c@g.us", "a@g.us"])
        self.assertEqual(self.calls,
                         [["a@g.us"], ["a@g.us", "b@g.us", "c@g.us"]])
        self.assertEqual(self.max_running, 1)

    def test_a_failed_run_does_not_stop_the_worker(self):
        self.run_queue(["boom@g.us"], ["b@g.us"])
        self.assertEqual(self.calls, [["boom@g.us"], ["b@g.us"]])

    def test_a_held_lock_is_waited_for(self):
        lock_fd = ingest._acquire_pipeline_lock()

        async def go():
            ingest._queue_threading(self.app, ["a@g.us"])
            await asyncio.sleep(0.05)
            self.assertEqual(self.calls, [])
            os.close(lock_fd)
            await ingest._thread_task
        with mock.patch.object(ingest, "_LOCK_RETRY_S", 0.01), \
                mock.patch.object(ingest, "_run_wa_web_thread", self.fake_thread):
            asyncio.run(go())
        self.assertEqual(self.calls, [["a@g.us"]])


class StepTimingTest(unittest.TestCase):
    """step_timing.sh lines reach the journal as one line per pipeline run."""

    def test_step_times_are_journaled_and_failures_still_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "run.sh"
            script.write_text(
                "set -euo pipefail\n"
                f". {Path(ingest.__file__).parent.parent / 'step_timing.sh'}\n"
                "echo 'INFO llm call gpt-x: 1.0s, 5 in, 3 out (2 reasoning)'\n"
                "step ok true\nstep soft false || true\nstep hard false\n"
                "echo unreachable\n")
            with mock.patch.object(ingest, "_PIPELINE_LOG", Path(tmp) / "p.log"), \
                    self.assertLogs("ingest", "INFO") as logs:
                rc, tail = asyncio.run(ingest._run_pipeline(["bash", str(script)]))
        self.assertNotEqual(rc, 0)
        self.assertNotIn("unreachable", tail)
        line = next(m for m in logs.output if "steps:" in m)
        self.assertRegex(line, r"run\.sh steps: ok \d+\.\ds, "
                               r"soft \d+\.\ds rc=1, hard \d+\.\ds rc=1$")
        self.assertIn("run.sh: INFO llm call gpt-x: 1.0s, 5 in, 3 out (2 reasoning)",
                      "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

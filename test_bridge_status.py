#!/usr/bin/env python3
"""The bridge's send poll is its heartbeat, and /api/bridge/status reads it.

On 2026-11-16 WhatsApp refused the bridge's protocol version and it halted. The
app showed day-old data and took sends that never went out, with no sign of it.

    uv run --with pytest pytest test_bridge_status.py
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import llm_provider
import server
from api import ingest
from llm_provider import OUT_OF_CREDITS_LOG

TOKEN = "test-bridge-token"


class BridgeStatusTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, ingest, "UNTHREAD_INGEST_TOKEN",
                        ingest.UNTHREAD_INGEST_TOKEN)
        ingest.UNTHREAD_INGEST_TOKEN = TOKEN
        self.addCleanup(ingest._bridge_seen.update, dict(ingest._bridge_seen))
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def poll(self, connected: int):
        r = self.client.get(f"/api/ingest/wa-web/send/pending?connected={connected}",
                            headers={"authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def status(self):
        return self.client.get("/api/bridge/status").json()

    def test_a_polling_connected_bridge_is_ok(self):
        self.poll(1)
        self.assertEqual(self.status(), {"ok": True, "reason": None, "since": None,
                                         "llm_out_of_credits_since": None})

    def test_silent_polls_mean_the_bridge_is_down(self):
        self.poll(1)
        ingest._bridge_seen["at"] -= ingest.BRIDGE_DOWN_AFTER_S + 1
        s = self.status()
        self.assertEqual((s["ok"], s["reason"]), (False, "bridge"))
        self.assertLess(s["since"], time.time() - ingest.BRIDGE_DOWN_AFTER_S)

    def test_a_long_whatsapp_disconnect_is_down_and_hands_out_no_sends(self):
        self.assertEqual(self.poll(0)["actions"], [])
        self.assertTrue(self.status()["ok"])   # a short reconnect is no outage
        ingest._bridge_seen["disconnected_since"] -= ingest.BRIDGE_DOWN_AFTER_S + 1
        self.poll(0)
        self.assertEqual(self.status()["reason"], "whatsapp")
        self.poll(1)
        self.assertTrue(self.status()["ok"])

    def test_an_empty_ai_account_shows_until_a_call_goes_through(self):
        self.addCleanup(ingest.llm_credits.update, dict(ingest.llm_credits))
        ingest._note_llm_credits(f"x\nERROR {OUT_OF_CREDITS_LOG} (gpt)\n")
        self.assertIsNotNone(self.status()["llm_out_of_credits_since"])
        ingest._note_llm_credits("step summarize 10ms rc=0\n")   # no call made
        self.assertIsNotNone(self.status()["llm_out_of_credits_since"])
        ingest._note_llm_credits("INFO llm call gpt: 3.0s, 10 in, 5 out\n")
        self.assertIsNone(self.status()["llm_out_of_credits_since"])


class OutOfCreditsTest(unittest.TestCase):
    def test_no_credits_is_its_own_error(self):
        def empty(*_):
            raise RuntimeError("Error code: 429 - You have no credits remaining")
        with mock.patch.object(llm_provider, "_openai_json", empty):
            with self.assertRaises(llm_provider.OutOfCredits):
                llm_provider.generate_json(None, "gpt-x", "p", {}, 10, 0)

    def test_other_errors_pass_through(self):
        def busy(*_):
            raise RuntimeError("Error code: 429 - rate limit")
        with mock.patch.object(llm_provider, "_openai_json", busy):
            with self.assertRaises(RuntimeError) as cm:
                llm_provider.generate_json(None, "gpt-x", "p", {}, 10, 0)
        self.assertNotIsInstance(cm.exception, llm_provider.OutOfCredits)


if __name__ == "__main__":
    unittest.main()

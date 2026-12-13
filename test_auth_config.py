#!/usr/bin/env python3
"""Tests for the auth wall's fail-closed config (config.AUTH_ENABLED).

The wall is on unless UNTHREAD_REQUIRE_AUTH=0, and the server refuses to
start while it is on and no Google client or operator is configured.

    uv run pytest test_auth_config.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import unittest
from unittest import mock

import config
from auth import users
from fastapi import HTTPException

HERE = os.path.dirname(os.path.abspath(__file__))


def _auth_enabled(value: str | None) -> bool:
    # config reads the flag at import, so each value needs a fresh interpreter.
    env = {k: v for k, v in os.environ.items() if k != "UNTHREAD_REQUIRE_AUTH"}
    if value is not None:
        env["UNTHREAD_REQUIRE_AUTH"] = value
    out = subprocess.run(
        [sys.executable, "-c", "import config; print(config.AUTH_ENABLED)"],
        capture_output=True, check=True, cwd=HERE, env=env, text=True)
    return out.stdout.strip() == "True"


class TestAuthEnabled(unittest.TestCase):
    def test_only_an_explicit_opt_out_turns_the_wall_off(self):
        for value in ("0", "false", "OFF"):
            self.assertFalse(_auth_enabled(value), value)
        for value in (None, "1", "", "nope"):
            self.assertTrue(_auth_enabled(value), value)


class TestCheckAuthConfig(unittest.TestCase):
    def _patch(self, enabled: bool, client_id: str, secret: str,
               operator: str = "operator@example.com"):
        return mock.patch.multiple(
            config, AUTH_ENABLED=enabled, GOOGLE_OAUTH_CLIENT_ID=client_id,
            GOOGLE_OAUTH_CLIENT_SECRET=secret, OPERATOR_EMAIL=operator)

    def test_refuses_with_the_wall_on_and_no_google_client(self):
        with self._patch(True, "id", ""):
            with self.assertRaises(RuntimeError) as cm:
                config.check_auth_config()
        msg = str(cm.exception)
        self.assertIn("GOOGLE_OAUTH_CLIENT_SECRET", msg)
        self.assertNotIn("GOOGLE_OAUTH_CLIENT_ID", msg)
        self.assertIn("UNTHREAD_REQUIRE_AUTH=0", msg)

    def test_refuses_with_the_wall_on_and_no_operator(self):
        with self._patch(True, "id", "secret", operator=""):
            with self.assertRaises(RuntimeError) as cm:
                config.check_auth_config()
        self.assertIn("Missing: OPERATOR_EMAIL.", str(cm.exception))

    def test_passes_with_the_google_client_set(self):
        with self._patch(True, "id", "secret"):
            config.check_auth_config()

    def test_passes_with_the_dev_opt_out(self):
        with self._patch(False, "", "", operator=""):
            config.check_auth_config()

    def test_server_refuses_to_start(self):
        import server
        from fastapi.testclient import TestClient
        with self._patch(True, "", ""), self.assertRaises(RuntimeError):
            with TestClient(server.app):
                pass


class TestOperatorGate(unittest.TestCase):
    def _login(self, operator: str, account_email: str):
        # The gate raises before the user DB is touched, so none is needed.
        with mock.patch.object(users, "OPERATOR_EMAIL", operator):
            asyncio.run(users.UserManager(None).oauth_callback(
                "google", "token", "id", account_email))

    def test_rejects_every_account_with_no_operator_set(self):
        with self.assertRaises(HTTPException) as cm:
            self._login("", "anyone@example.com")
        self.assertEqual(cm.exception.status_code, 403)

    def test_rejects_another_account(self):
        with self.assertRaises(HTTPException):
            self._login("operator@example.com", "stranger@example.com")

    def test_lets_the_operator_in_ignoring_case(self):
        with mock.patch.object(users.BaseUserManager, "oauth_callback",
                               new_callable=mock.AsyncMock) as login:
            self._login("Operator@Example.com", "operator@example.com")
        login.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

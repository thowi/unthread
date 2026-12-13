#!/usr/bin/env python3
"""Point the whole suite at a throwaway DB, before any test module is imported.

config.py and server.py read UNTHREAD_DB at IMPORT time, so the first module
to `import server` fixes the path for the entire process. Alphabetically that is
test_chat_name.py, which sets no override, so a full-suite run opened the REAL
archive path (config.DEFAULT_DB), created server's lifespan tables in it, then
died inside BEGIN IMMEDIATE (no `chats` table there) and left that transaction
open on the shared connection, after which every later test blocked for the full
30s busy timeout. Red suite, 95s runtime, and writes to the archive.

pytest imports conftest before collecting, so setting it here wins regardless of
collection order. Overriding unconditionally is deliberate: A test run must never
inherit an ambient UNTHREAD_DB pointing at real data.

Only pytest loads this file. Modules that also run under plain `python -m
unittest` keep their own fallback (see test_db_rollback.py).
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "db", "schema.sql")

# No paid calls from a test run, ever. config.api_key() reads the environment at
# CALL time, so clearing it here disables every genai client the suite could
# construct: The server's first pass on interest create is the one that would
# otherwise reach the network, and it costs money on a developer's own key.
#
# Set to empty, not removed: config.load_dotenv() fills in every key that is
# missing from .env at import, so a removed key came straight back. An empty
# one counts as set there, and as no key everywhere it is read.
for _k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
           "OPENAI_API_KEY"):
    os.environ[_k] = ""

# The tests call the API without a login, so they run with the dev opt-out of
# the auth wall (config.AUTH_ENABLED). Overridden for the same reason as the DB.
os.environ["UNTHREAD_REQUIRE_AUTH"] = "0"

_TMP = tempfile.mkdtemp(prefix="unthread-test-")
os.environ["UNTHREAD_DB"] = os.path.join(_TMP, "test.db")
# The media cache is NOT derived from the DB path: It defaults to <repo>/media,
# which a test that stores or sends an attachment would write into. Pointed at
# the same temp dir so a run leaves nothing behind.
os.environ.setdefault("UNTHREAD_MEDIA_CACHE", os.path.join(_TMP, "media"))

_conn = sqlite3.connect(os.environ["UNTHREAD_DB"])
with open(SCHEMA) as _f:
    _conn.executescript(_f.read())
_conn.close()

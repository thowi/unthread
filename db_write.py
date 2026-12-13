"""The one way to write through the server's shared connection (app.state.db).

Every write in server.py and api/ingest.py goes through ONE aiosqlite
connection. Python's sqlite3 opens an implicit transaction at a write's first
statement and holds it until that write's commit, and requests interleave at
every await. So two overlapping writes shared ONE transaction: The second one's
commit published the first one's half-done marks, and either side's rollback
discarded the other's work.
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import aiosqlite

logger = logging.getLogger(__name__)

# A write slower than this is journaled: Split into the wait for the app's own
# write lock and the time held (which includes SQLite's busy wait for the
# out-of-process pipeline), so `ut logs` tells the two causes apart.
_SLOW_WRITE_S = 1.0


@asynccontextmanager
async def write_tx(state) -> AsyncIterator[aiosqlite.Connection]:
    """Run one write alone on `state.db`: Take the app's write lock, yield the
    connection, then commit, or roll back if the block raised.

    Everything between the first statement and the commit belongs inside the
    block, and nothing slow does (a bridge send, an LLM call, a push): Every
    other write in the process waits for it. The lock is not reentrant, so a
    block must not call anything that opens a write_tx of its own."""
    queued = time.monotonic()
    async with state.write_lock:
        locked = time.monotonic()
        db = state.db
        try:
            yield db
        except BaseException:
            await db.rollback()
            raise
        else:
            await db.commit()
        finally:
            if (done := time.monotonic()) - queued >= _SLOW_WRITE_S:
                logger.warning("slow write: %.1fs waiting for the write lock, "
                               "%.1fs holding it", locked - queued, done - locked)

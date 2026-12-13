#!/usr/bin/env python3
"""The read-only connection pool (server.py `ReaderPool`).

Two properties carry the design, and both fail quietly if they regress: A pooled
connection that could write would land that write outside the commit chat_stats
depends on, and a pool that handed out one connection would be the shared
connection again under a new name.

    uv run --with pytest pytest test_reader_pool.py
"""
from __future__ import annotations

import asyncio
import unittest

import server


class ReaderPoolTest(unittest.TestCase):
    def test_pooled_connections_cannot_write(self):
        """mode=ro is the guard rail behind the convention. A read endpoint that
        grows a write must fail here rather than commit outside _archive_msgs's
        transaction, where chat_stats would silently stop matching."""
        async def go():
            pool = server.ReaderPool(1)
            await pool.open()
            try:
                async with pool.borrow() as db:
                    with self.assertRaises(Exception) as caught:
                        await db.execute("DELETE FROM chats")
                    return str(caught.exception)
            finally:
                await pool.close()
        self.assertIn("readonly", asyncio.run(go()).lower())

    def test_concurrent_borrows_get_different_connections(self):
        """The whole point: Two requests in flight must not queue on one
        connection's thread."""
        async def go():
            pool = server.ReaderPool(2)
            await pool.open()
            try:
                async with pool.borrow() as a, pool.borrow() as b:
                    return a is b
            finally:
                await pool.close()
        self.assertFalse(asyncio.run(go()))

    def test_a_connection_returns_to_the_pool(self):
        """A leak would strand the pool: The size+1-th request would wait for a
        connection that never comes back, with no error to see."""
        async def go():
            pool = server.ReaderPool(1)
            await pool.open()
            try:
                async with pool.borrow() as a:
                    first = a
                # Same connection, so the borrow before it released it.
                async with pool.borrow() as b:
                    return first is b
            finally:
                await pool.close()
        self.assertTrue(asyncio.run(go()))


if __name__ == "__main__":
    unittest.main()

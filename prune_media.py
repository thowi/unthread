#!/usr/bin/env python3
"""Purge cached media older than MEDIA_MAX_AGE_DAYS (default 1 year).

The media cache (cache_media.py) only holds recent media, but files age: A photo
cached when fresh crosses the 1-year line over time. This reclaims that disk by
deleting the cached file + its media_cache row for any message now older than the
cutoff. The app already shows a "removed (too old)" placeholder for such media
(server marks it media_removed), so nothing that was still displayed is lost.

Purely disk hygiene and idempotent: Run it periodically (or after a backup). The
originals stay in MEDIA_ROOT while that tree exists, so a purge is reversible by
lowering the cutoff and re-running cache_media.py.

Usage:
    uv run prune_media.py [--db ...] [--max-age-days N] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import time

from config import DEFAULT_DB, MEDIA_CACHE_DIR, MEDIA_MAX_AGE_DAYS

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("prune_media")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--max-age-days", type=int, default=MEDIA_MAX_AGE_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cutoff = int(time.time()) - args.max_age_days * 86400
    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    # Cached media whose message is now older than the cutoff.
    rows = conn.execute("""
        SELECT mc.msg_id, mc.rel_path, mc.bytes
        FROM media_cache mc JOIN messages m ON m.msg_id = mc.msg_id
        WHERE m.ts < ?
    """, (cutoff,)).fetchall()
    total_bytes = sum(r[2] for r in rows)
    logger.info("%d cached file(s) older than %d days (%.1f MB)%s",
                len(rows), args.max_age_days, total_bytes / 1e6,
                " [dry-run]" if args.dry_run else "")
    if args.dry_run or not rows:
        return 0

    root = MEDIA_CACHE_DIR.resolve()
    removed = freed = 0
    for msg_id, rel_path, nbytes in rows:
        path = (root / rel_path).resolve()
        # Confine to the cache dir before unlinking (defence-in-depth).
        if path.is_relative_to(root) and path.is_file():
            try:
                path.unlink()
            except OSError as e:
                logger.warning("could not delete %s: %s", rel_path, e)
                continue
        conn.execute("DELETE FROM media_cache WHERE msg_id = ?", (msg_id,))
        removed += 1
        freed += nbytes
    conn.commit()
    logger.info("pruned %d file(s), freed %.1f MB -> %s", removed, freed / 1e6, root)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

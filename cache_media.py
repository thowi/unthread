#!/usr/bin/env python3
"""Transcode message media into a local, preview-quality cache (no API, free).

The app resolves media from the ~2GB extracted backup tree (MEDIA_ROOT). This
step makes a small, self-contained copy under config.MEDIA_CACHE_DIR so the app
no longer depends on that tree being present:

  image/*  -> WebP, long edge capped at MEDIA_PREVIEW_MAX_PX, quality
              MEDIA_WEBP_QUALITY (EXIF orientation applied).
  video/*  -> H.264 mp4 scaled to MEDIA_VIDEO_HEIGHT, AAC audio.
  audio/*  -> copied as-is (already small/compressed).
  other    -> skipped (PDFs/vCards stay served from MEDIA_ROOT on fallback).

Only IN-SCOPE messages are cached (that's all the app shows). Each cached file is
"<msg_id>.<ext>" and recorded in the `media_cache` table. The server serves from
there first and falls back to MEDIA_ROOT on a miss. Idempotent: msg_ids already
in `media_cache` (with the file still present) are skipped unless --recache. The
cache is rebuildable and safe to prune.

Usage:
    uv run cache_media.py [--db ...] [--concurrency N] [--limit N]
                          [--kinds image,video,audio] [--recache] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import (
    DEFAULT_DB, MEDIA_CACHE_DIR, MEDIA_MAX_AGE_DAYS, MEDIA_PREVIEW_MAX_PX,
    MEDIA_ROOT, MEDIA_VIDEO_HEIGHT, MEDIA_WEBP_METHOD, MEDIA_WEBP_QUALITY,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("cache_media")


def _kind(mime: str | None) -> str | None:
    m = (mime or "").lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    return None


def candidates(conn: sqlite3.Connection, kinds: set[str], recache: bool,
               limit: int | None):
    """In-scope media messages of the requested kinds, minus those already
    cached (unless --recache). Returns (msg_id, src_path, mime, kind)."""
    # Only cache media newer than the max age: Older media is shown as "removed"
    # and would just be purged, so there's no point transcoding it.
    cutoff = int(time.time()) - MEDIA_MAX_AGE_DAYS * 86400
    rows = conn.execute("""
        SELECT m.msg_id, m.media_path, m.mime, c.media_base
        FROM messages m JOIN chats c ON c.chat_id = m.chat_id
        WHERE c.in_scope = 1 AND m.is_media = 1 AND m.media_path IS NOT NULL
          AND m.ts >= ?
    """, (cutoff,)).fetchall()
    cached = set()
    if not recache:
        cached = {r[0] for r in conn.execute("SELECT msg_id FROM media_cache")}
    root = MEDIA_ROOT.resolve()
    out = []
    for msg_id, media_path, mime, media_base in rows:
        kind = _kind(mime)
        if kind not in kinds or (msg_id in cached):
            continue
        rel = f"{media_base or ''}{media_path}"
        src = (root / rel).resolve()
        # Confine to MEDIA_ROOT and require a real file (skips vCard HTML etc.).
        if not str(src).startswith(str(root)) or not src.is_file():
            continue
        out.append((msg_id, src, mime, kind))
        if limit and len(out) >= limit:
            break
    return out


def _transcode_image(src: Path, dst: Path) -> None:
    from PIL import Image, ImageOps
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)          # honor camera orientation
        im.thumbnail((MEDIA_PREVIEW_MAX_PX, MEDIA_PREVIEW_MAX_PX))
        if im.mode in ("RGBA", "P", "LA"):
            im = im.convert("RGBA")
        else:
            im = im.convert("RGB")
        im.save(dst, "WEBP", quality=MEDIA_WEBP_QUALITY, method=MEDIA_WEBP_METHOD)


def _transcode_video(src: Path, dst: Path) -> None:
    # Downscale to MEDIA_VIDEO_HEIGHT (even width), H.264 + AAC, small + seekable.
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
         "-vf", f"scale=-2:'min({MEDIA_VIDEO_HEIGHT},ih)'",
         "-c:v", "libx264", "-crf", "28", "-preset", "veryfast",
         "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
         # Explicit muxer: The temp path ends in ".tmp", so ffmpeg can't infer it.
         "-f", "mp4", str(dst)],
        check=True, capture_output=True,
    )


def transcode_one(msg_id: int, src: Path, mime: str, kind: str):
    """Produce the cached file. Returns (rel_path, out_mime, bytes) or None."""
    tmp = None
    try:
        if kind == "image":
            rel, out_mime = f"{msg_id}.webp", "image/webp"
            dst = MEDIA_CACHE_DIR / rel
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            _transcode_image(src, tmp)
        elif kind == "video":
            rel, out_mime = f"{msg_id}.mp4", "video/mp4"
            dst = MEDIA_CACHE_DIR / rel
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            _transcode_video(src, tmp)
        else:  # audio: Copy verbatim, keep original extension + mime
            ext = src.suffix.lower() or ".bin"
            rel, out_mime = f"{msg_id}{ext}", mime
            dst = MEDIA_CACHE_DIR / rel
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            shutil.copyfile(src, tmp)
        os.replace(tmp, dst)                       # atomic publish
        return rel, out_mime, dst.stat().st_size
    except Exception as e:
        if tmp and Path(tmp).exists():
            try:
                Path(tmp).unlink()
            except OSError:
                pass
        logger.warning("msg %d (%s) failed: %s", msg_id, kind, str(e)[:90])
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--concurrency", type=int, default=max(2, (os.cpu_count() or 4) // 2))
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--kinds", default="image,video,audio",
                    help="comma list of image,video,audio")
    ap.add_argument("--recache", action="store_true", help="re-transcode even if cached")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    kinds = {k.strip() for k in args.kinds.split(",") if k.strip()}
    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    jobs = candidates(conn, kinds, args.recache, args.limit)
    by_kind: dict[str, int] = {}
    for _id, _s, _m, k in jobs:
        by_kind[k] = by_kind.get(k, 0) + 1
    logger.info("%d media to cache %s", len(jobs), by_kind or "")
    if args.dry_run or not jobs:
        return 0

    MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    done = written = 0
    total_bytes = 0

    def apply(msg_id, kind, result):
        nonlocal done, written, total_bytes
        done += 1
        if result is not None:
            rel, out_mime, nbytes = result
            conn.execute(
                "INSERT OR REPLACE INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
                "VALUES (?,?,?,?,?)", (msg_id, kind, rel, out_mime, nbytes))
            written += 1
            total_bytes += nbytes
        if done % 100 == 0:
            conn.commit()
            logger.info("cached %d/%d (%.0f MB)", done, len(jobs), total_bytes / 1e6)

    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {ex.submit(transcode_one, j[0], j[1], j[2], j[3]): j for j in jobs}
        for fut in as_completed(futs):
            msg_id, _src, _mime, kind = futs[fut]
            apply(msg_id, kind, fut.result())
    conn.commit()

    logger.info("done: %d/%d cached, %.1f MB -> %s",
                written, len(jobs), total_bytes / 1e6, MEDIA_CACHE_DIR)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

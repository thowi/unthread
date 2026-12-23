#!/usr/bin/env python3
"""Shared Gemini embedding call: The one place that hits the embeddings API.

Extracted from the (now-removed) per-message ``embed.py`` so the two remaining
callers: ``embed_threads.py`` (thread vectors) and ``server.py`` (semantic-search
query embedding): Share one retry ladder + usage-accounting implementation.

Just the API seam lives here: ``_embed_batch`` embeds a batch of texts with the
project's model/task-type/dim (``config``), retries transient 429/503 with
backoff, honours a caller-supplied ``RateLimiter`` on every attempt, and records
spend via ``genai_usage``. Batching, caching, and persistence stay in the callers.
"""
from __future__ import annotations

import logging
import time

import genai_usage
import llm_provider
from config import (
    EMBED_DIM as DIM, EMBED_MODEL as MODEL, EMBED_TASK_TYPE as TASK_TYPE,
)
from rate_limit import RateLimiter

logger = logging.getLogger("genai_embed")

# Retries per batch (mirrors news). Generous so a transient 503 "overloaded"
# spell doesn't abort a whole chunk.
_MAX_ATTEMPTS = 6


def _embed_batch(client, texts: list[str], limiter: RateLimiter,
                 task_type: str = TASK_TYPE) -> list[list[float]]:
    """Call Gemini for one batch. Retries with backoff on transient errors
    (429 rate-limit, 503 overloaded). Honors the limiter on every attempt.
    `task_type` defaults to the thread vectors' CLUSTERING.

    Raises `OutOfCredits` at once if the account is empty."""
    from google.genai import types

    for attempt in range(_MAX_ATTEMPTS):
        limiter.wait()
        try:
            with llm_provider.credit_watch(MODEL):
                result = client.models.embed_content(
                    model=MODEL,
                    contents=texts,
                    config=types.EmbedContentConfig(
                        task_type=task_type,
                        output_dimensionality=DIM,
                    ),
                )
            # Account for spend. Embed responses usually omit usage_metadata, so
            # fall back to a ~chars/4 input-token estimate (embeddings bill input
            # only). Best-effort: Never let accounting break the embed path.
            try:
                um = getattr(result, "usage_metadata", None)
                if um is not None:
                    genai_usage.record(MODEL, um)
                else:
                    genai_usage.record_tokens(
                        MODEL, sum(len(t) for t in texts) // 4, 0)
            except Exception:
                pass
            return [e.values for e in result.embeddings]
        except llm_provider.OutOfCredits:
            raise
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if "429" in msg or "rate" in low or "quota" in low:
                wait = 30 * (attempt + 1)
                logger.warning("embed batch rate-limited; sleeping %ds...", wait)
            elif "503" in msg or "unavailable" in low or "overloaded" in low:
                wait = min(90, 10 * (attempt + 1))
                logger.warning("embed batch 503 overloaded; retry in %ds...", wait)
            else:
                wait = 2 ** attempt
                logger.warning("embed batch failed (%s); retry in %ds...", msg[:80], wait)
            time.sleep(wait)
    raise RuntimeError("embed_batch failed after retries")

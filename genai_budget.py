"""Run-budget / circuit breaker for daily GenAI passes. Ported from ~/Code/news.

Caps the wall-clock a single pass may spend and trips fast on consecutive hard
failures (a Gemini 503 "overloaded" storm), so a pass returns cleanly instead of
running past a scheduled-job timeout. Items left unprocessed are simply retried
next run. Reserved for the later LLM passes (topic labels, summaries). The embed
pass uses only the RateLimiter + retry ladder.
"""

from __future__ import annotations

import time


class RunBudget:
    """Bounds one GenAI pass. Consult ``should_stop()`` before each item and feed
    each outcome to ``record()``."""

    def __init__(self, budget_sec: int, trip_consecutive: int, *, _clock=time.monotonic):
        self._clock = _clock
        self._deadline = _clock() + budget_sec
        self._budget_sec = budget_sec
        self._trip = trip_consecutive
        self._consec_fail = 0

    def record(self, ok: bool) -> None:
        """``ok=True`` for a real answer, ``False`` for a hard failure (all
        retries exhausted: The 503-storm signal)."""
        self._consec_fail = 0 if ok else self._consec_fail + 1

    def should_stop(self) -> str | None:
        """A human reason to stop the pass early, or ``None`` to keep going."""
        if self._clock() >= self._deadline:
            return f"time budget {self._budget_sec}s exhausted"
        if self._trip and self._consec_fail >= self._trip:
            return (
                f"circuit breaker tripped: {self._consec_fail} consecutive "
                "failures (API likely overloaded)"
            )
        return None

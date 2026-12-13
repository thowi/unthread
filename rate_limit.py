"""Rate limiters. Ported from ~/Code/news/rate_limit.py.

- ``RateLimiter``: Static minimum-interval limiter (well-behaved, documented
  limits: e.g. Gemini's embedding RPM). Used by the embed pass.
- ``AdaptiveRateLimiter``: AIMD (additive-increase, multiplicative-decrease)
  self-tuning limiter for undocumented/dynamic ceilings: Reserved for the
  later LLM passes (topic labels, summaries) where throughput vs. 429s matters.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)


class RateLimiter:
    """Minimum-interval rate limiter based on wall-clock monotonic time.

    Supports either ``rpm`` (requests per minute) or ``qps`` (queries per
    second). If both are given, the stricter interval wins.

    Tracks the *end* of the last call so long-running calls don't artificially
    push the next slot further out. Not thread-safe. One instance per thread.
    """

    def __init__(self, *, rpm: int = 0, qps: float = 0.0) -> None:
        intervals = []
        if rpm > 0:
            intervals.append(60.0 / rpm)
        if qps > 0:
            intervals.append(1.0 / qps)
        self.min_interval: float = max(intervals) if intervals else 0.0
        self._last: float = 0.0

    def wait(self) -> None:
        """Block until the next rate-limit slot is available, then return."""
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        delta = now - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.monotonic()


class AdaptiveRateLimiter:
    """AIMD rate limiter: Starts at ``initial_rpm``, climbs +1 after a clean
    streak, halves on 429. Same algorithm as TCP congestion control.

    Thread-safe: All mutations are guarded by an internal Lock.
    """

    def __init__(
        self,
        initial_rpm: int,
        *,
        min_rpm: int = 5,
        max_rpm: int = 60,
        increase_after_sec: float = 60.0,
        decrease_factor: float = 0.5,
        name: str = "adaptive",
    ) -> None:
        if not (0 < min_rpm <= initial_rpm <= max_rpm):
            raise ValueError(
                f"need 0 < min_rpm({min_rpm}) <= initial_rpm({initial_rpm}) "
                f"<= max_rpm({max_rpm})"
            )
        if not (0.0 < decrease_factor < 1.0):
            raise ValueError(f"decrease_factor must be in (0, 1), got {decrease_factor}")
        if increase_after_sec <= 0:
            raise ValueError(f"increase_after_sec must be > 0, got {increase_after_sec}")

        self._initial_rpm = initial_rpm
        self._min_rpm = min_rpm
        self._max_rpm = max_rpm
        self._increase_after_sec = increase_after_sec
        self._decrease_factor = decrease_factor
        self._name = name

        self._rpm: int = initial_rpm
        self._last_call: float = 0.0
        self._next_increase_at: float = time.monotonic() + increase_after_sec
        self._lock = threading.Lock()

    @property
    def current_rpm(self) -> int:
        return self._rpm

    def wait(self) -> None:
        with self._lock:
            min_interval = 60.0 / self._rpm if self._rpm > 0 else 0.0
            now = time.monotonic()
            delta = now - self._last_call
            sleep_for = min_interval - delta if delta < min_interval else 0.0
        if sleep_for > 0:
            time.sleep(sleep_for)
        with self._lock:
            self._last_call = time.monotonic()

    def on_success(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_increase_at:
                return
            if self._rpm >= self._max_rpm:
                self._next_increase_at = now + self._increase_after_sec
                return
            old = self._rpm
            self._rpm = min(self._rpm + 1, self._max_rpm)
            self._next_increase_at = now + self._increase_after_sec
            logger.info("%s: rpm %d → %d (%.0fs clean streak)",
                        self._name, old, self._rpm, self._increase_after_sec)

    def on_throttle(self) -> None:
        with self._lock:
            old = self._rpm
            new = max(int(self._rpm * self._decrease_factor), self._min_rpm)
            self._rpm = new
            self._next_increase_at = time.monotonic() + self._increase_after_sec
            if new != old:
                logger.info("%s: rpm %d → %d (429 received, ×%.2f)",
                            self._name, old, new, self._decrease_factor)
            else:
                logger.debug("%s: rpm at floor %d (429 received)", self._name, new)

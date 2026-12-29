"""The per-process rate limiters every endpoint shares."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Dict, List, Tuple

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig


class AdminRateLimiter:
    """Token bucket independent of direct push and public link traffic."""

    def __init__(self, per_minute: int, burst: int):
        self._rate = per_minute / 60
        self._burst = burst
        self._buckets: Dict[str, tuple[float, float]] = {}

    def is_rate_limited(self, key: str) -> bool:
        now = time.monotonic()
        # Idle callers regain a full bucket, so their records can be evicted.
        self._buckets = {
            k: v
            for k, v in self._buckets.items()
            if now - v[1] < self._burst / self._rate
        }
        tokens, last = self._buckets.get(key, (float(self._burst), now))
        tokens = min(self._burst, tokens + (now - last) * self._rate)
        limited = tokens < 1
        self._buckets[key] = (tokens if limited else tokens - 1, now)
        return limited


class SlidingWindowRateLimiter:
    def __init__(self, *, requests_per_burst: int, burst_duration_seconds: int):
        self._requests_per_burst = requests_per_burst
        self._window = burst_duration_seconds
        self._log: Dict[str, List[float]] = {}
        self._last_sweep = 0.0

    def is_rate_limited(self, key: str) -> bool:
        now = time.time()
        self._sweep(now)
        timestamps = [t for t in self._log.get(key, []) if now - t <= self._window]
        self._log[key] = timestamps
        if len(timestamps) >= self._requests_per_burst:
            return True
        timestamps.append(now)
        return False

    def _sweep(self, now: float) -> None:
        # Unauthenticated routes see every IP that ever reached them; drop the
        # quiet ones once per window so the log cannot grow for the process
        # lifetime.
        if now - self._last_sweep < self._window:
            return
        self._last_sweep = now
        for key, timestamps in list(self._log.items()):
            if all(now - t > self._window for t in timestamps):
                del self._log[key]

    def clear(self) -> None:
        self._log.clear()
        self._last_sweep = 0.0


_limiters: Dict[Tuple[str, int, int], SlidingWindowRateLimiter] = {}


def is_rate_limited(endpoint: str, key: str, config: PangeaChatConfig) -> bool:
    """Count one request by ``key`` against ``endpoint``'s limit, and say whether
    it is over: at most ``<endpoint>_requests_per_burst`` in any
    ``<endpoint>_burst_duration_seconds``.

    Resources naming the same endpoint share one budget, as room_preview and
    activity_session_previews do.
    """
    requests: int = getattr(config, f"{endpoint}_requests_per_burst")
    window: int = getattr(config, f"{endpoint}_burst_duration_seconds")
    limit = (endpoint, requests, window)
    limiter = _limiters.get(limit)
    if limiter is None:
        limiter = _limiters[limit] = SlidingWindowRateLimiter(
            requests_per_burst=requests, burst_duration_seconds=window
        )
    return limiter.is_rate_limited(key)


def forget_requests() -> None:
    """Empty every limit ``is_rate_limited`` keeps. For tests."""
    _limiters.clear()

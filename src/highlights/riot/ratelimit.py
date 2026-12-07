"""Client-side rate limiting for the Riot API.

Riot enforces app rate limits per routing value (each of europe, euw1, ... has its own
budget). Each limit is "at most `count` requests per `seconds`". We keep a log of recent
request times and wait until every limit has room, so we stay under Riot's fixed windows.
"""

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

Limit = tuple[int, float]  # (count, seconds)


def parse_limits(spec: str) -> list[Limit]:
    """Parse "20:1,100:120" (the X-App-Rate-Limit header format)."""
    limits = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        count, _, seconds = part.partition(":")
        limits.append((int(count), float(seconds)))
    if not limits:
        raise ValueError(f"No rate limits in {spec!r}")
    return limits


@dataclass
class _Window:
    count: int
    seconds: float
    times: deque[float] = field(default_factory=deque)


class RateLimiter:
    """Thread-safe limiter for a single routing value."""

    def __init__(
        self,
        limits: list[Limit],
        *,
        margin: float = 0.1,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._sleep = sleep
        self._margin = margin
        self._blocked_until = 0.0
        self._windows = [_Window(c, s) for c, s in limits]

    @property
    def limits(self) -> list[Limit]:
        return [(w.count, w.seconds) for w in self._windows]

    def set_limits(self, limits: list[Limit]) -> None:
        """Switch to new limits, e.g. the ones Riot reports for a production key."""
        with self._lock:
            if limits == self.limits:
                return
            history = max((w.times for w in self._windows), key=len, default=deque())
            self._windows = [_Window(c, s, deque(history)) for c, s in limits]

    def block_for(self, seconds: float) -> None:
        """Stop all requests for a while, e.g. after a 429 with Retry-After."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    def _wait_time(self, now: float) -> float:
        wait = self._blocked_until - now
        for w in self._windows:
            while w.times and w.times[0] <= now - w.seconds - self._margin:
                w.times.popleft()
            if len(w.times) >= w.count:
                oldest = w.times[len(w.times) - w.count]
                wait = max(wait, oldest + w.seconds + self._margin - now)
        return wait

    def acquire(self) -> float:
        """Block until a request may be sent. Returns the total time waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                wait = self._wait_time(now)
                if wait <= 0:
                    for w in self._windows:
                        w.times.append(now)
                    return waited
            self._sleep(wait)
            waited += wait


class RateLimiterRegistry:
    """One limiter per routing value, created on first use."""

    def __init__(self, limits: list[Limit], **limiter_kwargs) -> None:
        self._limits = limits
        self._kwargs = limiter_kwargs
        self._limiters: dict[str, RateLimiter] = {}
        self._lock = threading.Lock()

    def __getitem__(self, routing: str) -> RateLimiter:
        with self._lock:
            if routing not in self._limiters:
                self._limiters[routing] = RateLimiter(self._limits, **self._kwargs)
            return self._limiters[routing]

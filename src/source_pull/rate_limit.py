from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable

CEILING_CALLS = 10
CEILING_SECONDS = 60


class CeilingExceeded(RuntimeError):
    """More than the ceiling of calls in one window by request time: the run stops itself."""


class RateLimiter:
    def __init__(self, max_calls: int = CEILING_CALLS, per_seconds: float = CEILING_SECONDS, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 wall: Callable[[], float] | None = None):
        if max_calls <= 0 or per_seconds <= 0 or max_calls * CEILING_SECONDS > CEILING_CALLS * per_seconds:
            raise ValueError(f"at most {CEILING_CALLS} calls in {CEILING_SECONDS} seconds; "
                             f"{max_calls} in {per_seconds} is faster")
        self.max_calls = max_calls
        self.per_seconds = per_seconds
        self._clock = clock
        self._sleep = sleep
        self.wall = wall
        self._stamps: deque[float] = deque()
        self._wall_stamps: deque[float] = deque()
        self._hold_until: float | None = None

    def seed(self, ages: Iterable[float]) -> None:
        """Count calls made before this limiter existed, given how many seconds ago each one was made.

        A new process starts with an empty window; the calls an earlier process made in the last
        ``per_seconds`` still count against the ceiling.
        """
        now = self._clock()
        recent = sorted((float(a) for a in ages if 0.0 <= float(a) < self.per_seconds), reverse=True)
        self._stamps = deque(sorted([*self._stamps, *(now - age for age in recent)]))
        if self.wall is not None:
            wall_now = self.wall()
            self._wall_stamps = deque(sorted([*self._wall_stamps, *(wall_now - age for age in recent)]))

    def defer(self, seconds: float) -> None:
        """Hold every next call until ``seconds`` from now have passed."""
        until = self._clock() + max(float(seconds), 0.0)
        self._hold_until = until if self._hold_until is None else max(self._hold_until, until)

    def complete(self) -> None:
        """Count a slow request through its completion time."""
        if self._stamps:
            self._stamps[-1] = max(self._stamps[-1], self._clock())
        if self._wall_stamps:
            self._wall_stamps[-1] = max(self._wall_stamps[-1], self.wall())

    def acquire(self) -> None:
        """Wait until one more call fits the window, then count it."""
        while True:
            now = self._clock()
            if self._hold_until is not None and now < self._hold_until:
                self._sleep(self._hold_until - now)
                continue
            wait = self._wait(self._stamps, now)
            wall_now = self.wall() if self.wall is not None else None
            if wall_now is not None:
                wait = max(wait, self._wait(self._wall_stamps, wall_now))
            if wait <= 0:
                self._stamps.append(now)
                if wall_now is not None:
                    self._wall_stamps.append(wall_now)
                return
            self._sleep(wait)

    def _wait(self, stamps: deque[float], now: float) -> float:
        """Seconds until one more call fits the window of ``stamps``; 0 when it fits now."""
        while stamps and now - stamps[0] >= self.per_seconds:
            stamps.popleft()
        if len(stamps) < self.max_calls:
            return 0.0
        return stamps[-self.max_calls] + self.per_seconds - now


def live_limiter() -> RateLimiter:
    """The limiter a pull process uses: the ceiling on the monotonic clock and on the wall clock it stores."""
    return RateLimiter(wall=time.time)

from __future__ import annotations


class TwoClocks:
    """A monotonic clock and a wall clock that move together until ``step_wall`` moves the wall clock alone."""

    def __init__(self):
        self.mono = 1000.0
        self.offset = 0.0

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.mono + self.offset

    def sleep(self, seconds):
        self.mono += max(seconds, 0.0)

    def step_wall(self, seconds):
        self.offset += seconds


def _eleven_calls(limiter, clocks, *, step_after: int, step: float) -> list[float]:
    """Wall times of eleven calls of 0.4 s each; the wall clock steps after call ``step_after``."""
    stamps = []
    for n in range(11):
        limiter.acquire()
        stamps.append(clocks.wall())  # the connector stores the wall time the request leaves
        clocks.mono += 0.4
        limiter.complete()
        if n == step_after:
            clocks.step_wall(step)
    return stamps


def test_a_wall_clock_stepping_back_does_not_put_eleven_calls_in_one_stored_window():
    from source_pull.rate_limit import RateLimiter

    clocks = TwoClocks()
    limiter = RateLimiter(clock=clocks.monotonic, wall=clocks.wall, sleep=clocks.sleep)
    stamps = _eleven_calls(limiter, clocks, step_after=9, step=-4.0)
    assert stamps[10] - stamps[0] >= 60.0


def test_a_wall_clock_stepping_forward_does_not_speed_the_calls_up():
    from source_pull.rate_limit import RateLimiter

    clocks = TwoClocks()
    limiter = RateLimiter(clock=clocks.monotonic, wall=clocks.wall, sleep=clocks.sleep)
    start = clocks.monotonic()
    _eleven_calls(limiter, clocks, step_after=9, step=+4.0)
    assert clocks.monotonic() - 0.4 - start >= 60.0  # the eleventh call left at least 60 s after the first


def test_seeded_calls_count_on_both_clocks():
    from source_pull.rate_limit import RateLimiter

    clocks = TwoClocks()
    limiter = RateLimiter(clock=clocks.monotonic, wall=clocks.wall, sleep=clocks.sleep)
    limiter.seed([54.0, 48.0, 42.0, 36.0, 30.0, 24.0, 18.0, 12.0, 6.0, 1.0])
    clocks.step_wall(-3.0)
    limiter.acquire()
    assert clocks.mono == 1009.0  # 6 s for the monotonic window, 3 s more for the wall clock's


def test_the_live_limiter_keeps_the_wall_clock_window():
    import time

    from source_pull.rate_limit import live_limiter

    assert live_limiter().wall is time.time

import pytest

from highlights.riot.ratelimit import RateLimiter, parse_limits
from tests.fakes import FakeClock


def limiter(spec: str, clock: FakeClock, margin: float = 0.0) -> RateLimiter:
    return RateLimiter(parse_limits(spec), margin=margin, clock=clock, sleep=clock.sleep)


def test_parse_limits():
    assert parse_limits("20:1,100:120") == [(20, 1.0), (100, 120.0)]
    with pytest.raises(ValueError):
        parse_limits("")


def test_burst_within_short_limit_does_not_wait():
    clock = FakeClock()
    rl = limiter("20:1,100:120", clock)
    for _ in range(20):
        assert rl.acquire() == 0
    assert clock.slept == []


def test_short_limit_waits_one_second():
    clock = FakeClock()
    rl = limiter("20:1,100:120", clock)
    for _ in range(20):
        rl.acquire()
    assert rl.acquire() == pytest.approx(1.0)


def test_long_limit_caps_requests_per_two_minutes():
    clock = FakeClock()
    rl = limiter("20:1,100:120", clock)
    start = clock.now
    for _ in range(101):
        rl.acquire()
    # 100 requests fit in the first window; the 101st waits until 120 s after the first.
    assert clock.now - start == pytest.approx(120.0)


def test_block_for_delays_next_request():
    clock = FakeClock()
    rl = limiter("20:1", clock)
    rl.block_for(7)
    assert rl.acquire() == pytest.approx(7)


def test_set_limits_keeps_history():
    clock = FakeClock()
    rl = limiter("20:1", clock)
    for _ in range(5):
        rl.acquire()
    rl.set_limits([(5, 1.0)])
    assert rl.acquire() == pytest.approx(1.0)

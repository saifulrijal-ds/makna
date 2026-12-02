"""WP-22B acceptance 3: the rate limiter, with a fake clock (nothing here sleeps)."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from evals.agent.limiter import DAY, MINUTE, RateLimiter
from evals.agent.model import DailyCapReached, SetupError

from .agent_harness_support import FakeClock, small_limits


def limiter(clock: FakeClock, **limits: int | float) -> RateLimiter:
    return RateLimiter(small_limits(**limits), clock=clock)


def test_requests_per_minute_never_exceed_the_limit_in_any_window_of_60_seconds() -> None:
    clock = FakeClock()
    rl = limiter(clock, requests_per_minute=5)
    times = []
    for _ in range(23):
        rl.acquire(10)
        times.append(clock.time)
    for i, t in enumerate(times):
        in_window = [u for u in times[i:] if u < t + MINUTE]
        assert len(in_window) <= 5
    assert times[5] - times[0] >= MINUTE and clock.slept  # the sixth waited for the first


def test_tokens_per_minute_stay_within_the_limit_and_a_big_request_waits_for_room() -> None:
    clock = FakeClock()
    rl = limiter(clock, tokens_per_minute=1000)
    log: list[tuple[float, int]] = []
    for size in (400, 400, 400, 300, 900, 100, 600):
        rl.acquire(size)
        log.append((clock.time, size))
    for i, (t, _) in enumerate(log):
        used = sum(n for u, n in log[i:] if u < t + MINUTE)
        assert used <= 1000, (i, used)


def test_a_request_larger_than_the_whole_limit_goes_alone_after_the_window_empties() -> None:
    clock = FakeClock()
    rl = limiter(clock, tokens_per_minute=100)
    rl.acquire(60)
    start = clock.time
    rl.acquire(500)  # cannot ever fit: it waits for the window to empty, then goes
    assert clock.time - start == pytest.approx(MINUTE)
    rl.acquire(10)
    assert clock.time - start == pytest.approx(2 * MINUTE)  # and it holds the window alone


def test_the_reported_tokens_replace_the_estimate() -> None:
    clock = FakeClock()
    rl = limiter(clock, tokens_per_minute=1000)
    first = rl.acquire(900)
    rl.settle(first, 100)
    rl.acquire(850)  # fits only because the first call used 100, not 900
    assert clock.slept == []
    second = rl.acquire(10)
    assert second is not None


def test_a_request_waits_only_as_long_as_it_needs() -> None:
    clock = FakeClock()
    rl = limiter(clock, requests_per_minute=2)
    rl.acquire(1)
    clock.time += 20
    rl.acquire(1)
    start = clock.time
    rl.acquire(1)
    assert clock.time - start == pytest.approx(MINUTE - 20)  # until the first leaves the window


def test_the_daily_cap_stops_cleanly_and_does_not_wait_a_day() -> None:
    clock = FakeClock()
    rl = limiter(clock, requests_per_day=3)
    for _ in range(3):
        rl.acquire(1)
        clock.time += 10
    with pytest.raises(DailyCapReached) as stop:
        rl.acquire(1)
    assert stop.value.cap == 3
    assert stop.value.resume_after == pytest.approx(1_000_000.0 + DAY)  # the first one leaves
    assert clock.slept == []
    assert stop.value.resume_after is not None
    clock.time = stop.value.resume_after + 1
    rl.acquire(1)  # a day later one request fits again


def test_the_day_counter_survives_a_restart(tmp_path: Path) -> None:
    clock = FakeClock()
    path = tmp_path / "limiter.json"
    first = RateLimiter(small_limits(requests_per_day=4), state_path=path, clock=clock)
    for _ in range(3):
        first.acquire(1)
    restarted = RateLimiter(small_limits(requests_per_day=4), state_path=path, clock=clock)
    assert restarted.requests_today() == 3
    restarted.acquire(1)
    with pytest.raises(DailyCapReached):
        RateLimiter(small_limits(requests_per_day=4), state_path=path, clock=clock).acquire(1)
    assert len(json.loads(path.read_text())["requests"]) == 4


def test_requests_older_than_a_day_are_forgotten_on_restart(tmp_path: Path) -> None:
    clock = FakeClock()
    path = tmp_path / "limiter.json"
    path.write_text(json.dumps({"requests": [clock.time - DAY - 5, clock.time - 100]}))
    rl = RateLimiter(small_limits(requests_per_day=2), state_path=path, clock=clock)
    assert rl.requests_today() == 1
    rl.acquire(1)
    assert len(json.loads(path.read_text())["requests"]) == 2


def test_an_unreadable_state_file_stops_the_command_and_is_not_forgotten(tmp_path: Path) -> None:
    path = tmp_path / "limiter.json"
    for text in ("not json", '{"requests": "x"}', "[]"):
        path.write_text(text)
        with pytest.raises(SetupError, match="limiter.json"):
            RateLimiter(small_limits(), state_path=path, clock=FakeClock())


def test_the_back_off_doubles_up_to_its_maximum_with_jitter() -> None:
    rl = limiter(FakeClock(), backoff_seconds=2.0, max_backoff_seconds=20.0)
    rng = random.Random(1)
    for attempt, ceiling in enumerate((2, 4, 8, 16, 20, 20, 20)):
        for _ in range(20):
            assert ceiling / 2 <= rl.backoff_seconds(attempt, rng) <= ceiling


def test_limits_must_make_sense() -> None:
    with pytest.raises(ValueError):
        small_limits(requests_per_minute=0)
    with pytest.raises(ValueError):
        small_limits(retry_limit=-1)
    with pytest.raises(ValueError):
        small_limits(backoff_seconds=0)

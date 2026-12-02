"""The rate limiter and the retry back-off (docs/EVALS.md section 5.5).

Every model call waits for `RateLimiter.acquire`, which keeps three limits of `evals/agent.toml`:

- **requests per minute** and **tokens per minute**, over a sliding window of 60 seconds. A call
  counts its estimate of the tokens it will send when it is made, and the count the provider
  reports once it has answered (`settle`);
- **requests per day**, over the last 24 hours. A request that is sent counts, retries and failed
  ones too (the provider counts them). When the cap is reached, `acquire` raises
  `DailyCapReached`: the run stops cleanly and the finished runs are kept. The requests of the last
  24 hours are kept in `limiter.json` in the run directory, so the cap holds across restarts.

`backoff_seconds` is the wait before a retry that has no delay from the provider: exponential with
jitter, up to `max_backoff_seconds`. The clock and the sleep are parameters, so the tests run with
a fake clock and never sleep.
"""

from __future__ import annotations

import json
import os
import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from evals.agent.model import DailyCapReached, SetupError

MINUTE = 60.0
DAY = 86_400.0
STATE_FILE = "limiter.json"


@dataclass(frozen=True)
class Limits:
    requests_per_minute: int = 5
    tokens_per_minute: int = 100_000
    requests_per_day: int = 200
    retry_limit: int = 5
    backoff_seconds: float = 2.0
    max_backoff_seconds: float = 60.0
    max_wait_seconds: float = 900.0
    """The longest delay a provider may ask for that the harness will wait out."""

    def __post_init__(self) -> None:
        for name in ("requests_per_minute", "tokens_per_minute", "requests_per_day"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.retry_limit < 0 or self.backoff_seconds <= 0:
            raise ValueError("retry_limit must not be negative and backoff_seconds must be above 0")


@dataclass
class Clock:
    """Seconds since the epoch, and a way to wait. The defaults are the real ones."""

    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


class _Entry:
    __slots__ = ("at", "tokens")

    def __init__(self, at: float, tokens: int) -> None:
        self.at = at
        self.tokens = tokens


class RateLimiter:
    def __init__(
        self, limits: Limits, *, state_path: Path | None = None, clock: Clock | None = None
    ) -> None:
        self.limits = limits
        self.clock = clock or Clock()
        self._state_path = state_path
        self._window: deque[_Entry] = deque()
        self._day: list[float] = self._load(state_path) if state_path else []

    @staticmethod
    def _load(path: Path) -> list[float]:
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return [float(t) for t in data["requests"]]
        except (OSError, ValueError, KeyError, TypeError):
            # Forgetting the count would let a restart go past the cap, so it is not forgotten
            raise SetupError(
                f"{path.name} in the run directory cannot be read; fix it or remove it (removing "
                "it forgets the requests already made today)"
            ) from None

    def _save(self) -> None:
        if self._state_path is None:
            return
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"requests": self._day}), encoding="utf-8")
        os.replace(temporary, self._state_path)

    def requests_today(self) -> int:
        """Requests counted in the last 24 hours."""
        cutoff = self.clock.now() - DAY
        return sum(1 for t in self._day if t > cutoff)

    def acquire(self, estimated_tokens: int) -> _Entry:
        """Wait until one more request of about `estimated_tokens` fits the limits, then count
        it. Raises `DailyCapReached` when the daily cap is used up (it does not wait for a day)."""
        limits = self.limits
        while True:
            now = self.clock.now()
            self._day = [t for t in self._day if t > now - DAY]
            if len(self._day) >= limits.requests_per_day:
                raise DailyCapReached(limits.requests_per_day, min(self._day) + DAY)
            while self._window and self._window[0].at <= now - MINUTE:
                self._window.popleft()
            wait = 0.0
            entries = list(self._window)
            if len(entries) >= limits.requests_per_minute:
                blocker = entries[len(entries) - limits.requests_per_minute]
                wait = max(wait, blocker.at + MINUTE - now)
            used = sum(e.tokens for e in entries)
            if entries and used + estimated_tokens > limits.tokens_per_minute:
                # the oldest entries must leave until the request fits (or the window is empty:
                # a request larger than the whole limit goes alone)
                freed = used
                last = None
                for entry in entries:
                    last = entry
                    freed -= entry.tokens
                    if freed + estimated_tokens <= limits.tokens_per_minute:
                        break
                assert last is not None
                wait = max(wait, last.at + MINUTE - now)
            if wait <= 0:
                break
            self.clock.sleep(wait)
        entry = _Entry(now, estimated_tokens)
        self._window.append(entry)
        self._day.append(now)
        self._save()
        return entry

    def settle(self, entry: _Entry, actual_tokens: int) -> None:
        """Replace the estimate of a request by the count the provider reported."""
        entry.tokens = max(0, actual_tokens)

    def backoff_seconds(self, attempt: int, rng: random.Random) -> float:
        """The wait before retry number `attempt` (0 for the first retry) when the provider gave
        no delay: `backoff_seconds` doubled each time, at most `max_backoff_seconds`, then a
        random share between a half and all of it."""
        delay = min(self.limits.max_backoff_seconds, self.limits.backoff_seconds * 2**attempt)
        return float(delay * rng.uniform(0.5, 1.0))

"""Pieces for the WP-22B tests: a fake clock, the Gemini fixtures, an adapter on a mock transport,
and a toolbox that answers from a table. No test of the harness calls a network: the transport of
every adapter here is `httpx.MockTransport`, and `block_real_network` makes a real one fail."""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from evals.agent.gemini import GeminiModel
from evals.agent.limiter import Clock, Limits, RateLimiter
from evals.agent.model import ToolDecl

FIXTURES = Path(__file__).parent / "fixtures" / "gemini"
FAKE_KEY = "AIzaSyTESTONLY-not-a-real-key-0123456789abcd"
MODEL = "gemini-3.5-flash"


def fixture(name: str) -> dict[str, Any]:
    data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def response_of(name: str) -> httpx.Response:
    data = fixture(name)
    return httpx.Response(data["status"], json=data["body"], headers=data.get("headers"))


class FakeClock(Clock):
    """Time that moves only when something sleeps. `slept` lists every wait."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.time = start
        self.slept: list[float] = []
        super().__init__(now=self._now, sleep=self._sleep)

    def _now(self) -> float:
        return self.time

    def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.time += seconds


def small_limits(**changes: Any) -> Limits:
    values: dict[str, Any] = {
        "requests_per_minute": 1000,
        "tokens_per_minute": 10**9,
        "requests_per_day": 10_000,
        "retry_limit": 3,
        "backoff_seconds": 2.0,
        "max_backoff_seconds": 60.0,
        "max_wait_seconds": 900.0,
    }
    values.update(changes)
    return Limits(**values)


@dataclass
class Mocked:
    model: GeminiModel
    clock: FakeClock
    limiter: RateLimiter
    requests: list[httpx.Request] = field(default_factory=list)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


Handler = Callable[[httpx.Request], httpx.Response]


def mocked_gemini(
    handler: Handler | Sequence[str | httpx.Response | Exception],
    *,
    limits: Limits | None = None,
    clock: FakeClock | None = None,
    state_path: Path | None = None,
    key: str = FAKE_KEY,
    model_id: str = MODEL,
    **kwargs: Any,
) -> Mocked:
    """A `GeminiModel` whose HTTP goes to `handler`, or through a list of answers (a fixture name,
    a response, or an exception to raise), the last one repeating."""
    clock = clock or FakeClock()
    limiter = RateLimiter(limits or small_limits(), state_path=state_path, clock=clock)
    seen: list[httpx.Request] = []

    if callable(handler):
        call = handler
    else:
        answers = list(handler)

        def call(request: httpx.Request) -> httpx.Response:
            answer = answers[min(len(seen) - 1, len(answers) - 1)]
            if isinstance(answer, Exception):
                raise answer
            return response_of(answer) if isinstance(answer, str) else answer

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return call(request)

    model = GeminiModel(
        model_id=model_id,
        api_key=key,
        limiter=limiter,
        transport=httpx.MockTransport(wrapped),
        rng=random.Random(7),
        **kwargs,
    )
    return Mocked(model, clock, limiter, seen)


class TableToolbox:
    """A toolbox that answers each tool by name from a table of results (or a function)."""

    def __init__(
        self,
        results: Mapping[str, str | Callable[[dict[str, Any]], str]] | None = None,
        declarations: Sequence[ToolDecl] | None = None,
    ) -> None:
        self.results = dict(results or {})
        self.declarations = tuple(
            declarations
            if declarations is not None
            else [ToolDecl(name, f"tool {name}", {"type": "object"}) for name in self.results]
        )
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        result = self.results.get(name, '{"error": "no such tool"}')
        return result(arguments) if callable(result) else result


def block_real_network(monkeypatch: Any) -> None:
    """A test must never reach the real API: a real HTTP transport fails the test."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test tried to make a real HTTP call")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)

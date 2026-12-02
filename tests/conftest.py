"""Mark each test with its tier, taken from the directory it lives in."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

TIERS = ("unit", "integration", "engine")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        parts = Path(str(item.path)).parts
        for tier in TIERS:
            if "tests" in parts and tier in parts[parts.index("tests") + 1 :]:
                item.add_marker(getattr(pytest.mark, tier))


GEMINI_HOST = "generativelanguage.googleapis.com"


@pytest.fixture(autouse=True)
def _never_call_the_real_gemini_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test of any tier calls the real model API (docs/EVALS.md section 5.5): an HTTP request
    to the Gemini host through a real httpx transport fails the test. Mock transports never
    reach a real one, so tests that use them are not touched."""
    import httpx

    real = httpx.HTTPTransport.handle_request
    real_async = httpx.AsyncHTTPTransport.handle_async_request

    def guard(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host == GEMINI_HOST:
            raise AssertionError("a test tried to call the real Gemini API")
        return real(self, request)

    async def guard_async(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host == GEMINI_HOST:
            raise AssertionError("a test tried to call the real Gemini API")
        return await real_async(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guard)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guard_async)


@pytest.fixture(autouse=True, scope="session")
def _never_download_a_model() -> Iterator[None]:
    """No test downloads an embedding model (WP-07 acceptance 5): fastembed goes offline."""
    import os

    before = os.environ.get("HF_HUB_OFFLINE")
    os.environ["HF_HUB_OFFLINE"] = "1"
    yield
    if before is None:
        os.environ.pop("HF_HUB_OFFLINE", None)
    else:
        os.environ["HF_HUB_OFFLINE"] = before

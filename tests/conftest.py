"""Mark each test with its tier, taken from the directory it lives in."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

TIERS = ("unit", "integration", "engine")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        parts = Path(str(item.path)).parts
        for tier in TIERS:
            if "tests" in parts and tier in parts[parts.index("tests") + 1 :]:
                item.add_marker(getattr(pytest.mark, tier))


GEMINI_HOST = "generativelanguage.googleapis.com"
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def is_gemini_host(host: object) -> bool:
    """The host as any spelling of it: case and a trailing dot do not make another host."""
    return str(host).rstrip(".").lower() == GEMINI_HOST


@pytest.fixture(autouse=True)
def _never_call_the_real_gemini_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test of any tier calls the real model API (docs/EVALS.md section 5.5). A request to the
    Gemini host through a real transport of httpx, httpx2 (the MCP SDK's client) or urllib3
    (`requests`) fails the test, whatever the spelling of the host; so does any look-up or
    connection to it through the `socket` module (`urllib.request`, `http.client`, others). The
    proxy variables are removed too: in the build container a proxy adds the real key to such a
    request, so a client that this guard missed must not be able to reach it. Mock transports
    never reach a real transport, so tests that use them are not touched."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    def refuse() -> None:
        raise AssertionError("a test tried to call the real Gemini API")

    import httpx
    import httpx2
    import urllib3.connectionpool

    for library in (httpx, httpx2):
        for cls, method in (
            (library.HTTPTransport, "handle_request"),
            (library.AsyncHTTPTransport, "handle_async_request"),
        ):
            real = getattr(cls, method)
            if method == "handle_request":

                def sync_guard(self: Any, request: Any, _real: Any = real) -> Any:
                    if is_gemini_host(request.url.host):
                        refuse()
                    return _real(self, request)

                monkeypatch.setattr(cls, method, sync_guard)
            else:

                async def async_guard(self: Any, request: Any, _real: Any = real) -> Any:
                    if is_gemini_host(request.url.host):
                        refuse()
                    return await _real(self, request)

                monkeypatch.setattr(cls, method, async_guard)

    pool = urllib3.connectionpool.HTTPConnectionPool
    real_urlopen = pool.urlopen

    def urlopen_guard(self: Any, *args: Any, **kwargs: Any) -> Any:
        if is_gemini_host(self.host):
            refuse()
        return real_urlopen(self, *args, **kwargs)

    monkeypatch.setattr(pool, "urlopen", urlopen_guard)

    # The last layer sits under every client, the standard library's `urllib.request` and
    # `http.client` and any other: nothing may look up or connect to the Gemini host.
    import socket

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo_guard(host: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if is_gemini_host(host):
            refuse()
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo_guard)

    real_create_connection = socket.create_connection

    def create_connection_guard(address: Any, *args: Any, **kwargs: Any) -> Any:
        if is_gemini_host(address[0]):
            refuse()
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection_guard)

    for name in ("gethostbyname", "gethostbyname_ex"):
        real_lookup = getattr(socket, name)

        def lookup_guard(host: Any, _real: Any = real_lookup) -> Any:
            if is_gemini_host(host):
                refuse()
            return _real(host)

        monkeypatch.setattr(socket, name, lookup_guard)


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

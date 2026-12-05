"""WP-22B safety review M4: the autouse guard of tests/conftest.py stops every HTTP client that is
installed, whatever the spelling of the host, and removes the proxy variables."""

from __future__ import annotations

import os

import httpx
import httpx2
import pytest

from tests.conftest import is_gemini_host

HOST = "generativelanguage.googleapis.com"
URL = f"https://{HOST}/v1beta/models/x:generateContent"
MESSAGE = "real Gemini API"


def test_httpx_sync_and_async_are_stopped() -> None:
    with pytest.raises(AssertionError, match=MESSAGE):
        httpx.Client().post(URL)

    async def go() -> None:
        async with httpx.AsyncClient() as client:
            await client.post(URL)

    import asyncio

    with pytest.raises(AssertionError, match=MESSAGE):
        asyncio.run(go())


def test_httpx2_the_client_of_the_mcp_sdk_is_stopped_sync_and_async() -> None:
    with pytest.raises(AssertionError, match=MESSAGE):
        httpx2.Client().post(URL)

    async def go() -> None:
        async with httpx2.AsyncClient() as client:
            await client.post(URL)

    import asyncio

    with pytest.raises(AssertionError, match=MESSAGE):
        asyncio.run(go())


def test_requests_through_urllib3_is_stopped() -> None:
    requests = pytest.importorskip("requests")
    with pytest.raises(AssertionError, match=MESSAGE):
        requests.post(URL, timeout=1)


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}./x",  # a trailing dot
        f"https://{HOST.upper()}/x",
        "https://GenerativeLanguage.googleapis.com./x",
        f"http://{HOST}/x",
    ],
)
def test_another_spelling_of_the_host_is_the_same_host(url: str) -> None:
    assert is_gemini_host(httpx.URL(url).host)
    with pytest.raises(AssertionError, match=MESSAGE):
        httpx.Client().get(url)
    with pytest.raises(AssertionError, match=MESSAGE):
        httpx2.Client().get(url)


def test_the_proxy_variables_are_gone_so_that_a_missed_client_cannot_use_the_key_proxy() -> None:
    assert not [name for name in os.environ if "proxy" in name.lower()]


def test_a_tunnel_through_a_named_proxy_is_stopped() -> None:
    """The safety re-review of fix round 3, G2: with a proxy named on purpose, the only name
    looked up is the proxy's, so the tunnel itself is guarded (urllib's `ProxyHandler` uses it)."""
    import http.client
    import urllib.request

    connection = http.client.HTTPSConnection("127.0.0.1", 9, timeout=2)
    with pytest.raises(AssertionError, match=MESSAGE):
        connection.set_tunnel(HOST, 443)
    with pytest.raises(AssertionError, match=MESSAGE):
        connection.set_tunnel(f"{HOST.upper()}.:443")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": "http://127.0.0.1:9"})
    )
    with pytest.raises(AssertionError, match=MESSAGE):
        opener.open(URL, timeout=2)


def test_a_raw_socket_connection_is_stopped() -> None:
    import socket

    with socket.socket() as raw, pytest.raises(AssertionError, match=MESSAGE):
        raw.connect((HOST, 443))
    with socket.socket() as raw, pytest.raises(AssertionError, match=MESSAGE):
        raw.connect_ex((HOST + ".", 443))


def test_another_host_is_not_touched_by_the_guard() -> None:
    assert not is_gemini_host("example.com") and not is_gemini_host("localhost")
    with pytest.raises(httpx.ConnectError):  # a closed local port: a real attempt, no guard
        httpx.Client(timeout=2).get("http://127.0.0.1:9/")


def test_urllib_request_and_http_client_are_stopped_at_the_socket() -> None:
    import http.client
    import urllib.request

    with pytest.raises(AssertionError, match=MESSAGE):
        urllib.request.urlopen(URL, timeout=1)  # noqa: S310
    with pytest.raises(AssertionError, match=MESSAGE):
        connection = http.client.HTTPSConnection(HOST, timeout=1)
        connection.request("POST", "/v1beta/models/x:generateContent")
    with pytest.raises(AssertionError, match=MESSAGE):
        http.client.HTTPConnection(f"{HOST.upper()}.", timeout=1).request("GET", "/")


def test_the_socket_module_is_guarded_for_every_way_to_reach_the_host() -> None:
    import socket

    for attempt in (
        lambda: socket.getaddrinfo(HOST, 443),
        lambda: socket.getaddrinfo(HOST.encode(), 443),
        lambda: socket.getaddrinfo(f"{HOST.upper()}.", 443),
        lambda: socket.create_connection((HOST, 443), timeout=1),
        lambda: socket.gethostbyname(HOST),
        lambda: socket.gethostbyname_ex(HOST),
    ):
        with pytest.raises(AssertionError, match=MESSAGE):
            attempt()


def test_the_socket_guard_leaves_other_hosts_alone() -> None:
    import socket

    assert socket.getaddrinfo("127.0.0.1", 80)
    with pytest.raises(OSError):  # a closed local port: a real attempt, no guard
        socket.create_connection(("127.0.0.1", 9), timeout=2)

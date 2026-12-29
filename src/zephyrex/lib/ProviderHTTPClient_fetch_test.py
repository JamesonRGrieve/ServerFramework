# SPDX-License-Identifier: AGPL-3.0-or-later
"""ProviderHTTPClient.fetch against a local server: the body cap, redirects
followed and each one checked by the SSRF guard (a public page cannot
bounce the server into a private address), redirect loops, and typed
errors."""

import asyncio
import gzip
from typing import AsyncIterator

import httpx
import pytest

from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    PermanentExternalError,
    RateLimitExternalError,
    TransientExternalError,
)
from zephyrex.lib import ProviderHTTPClient as module
from zephyrex.lib.ProviderHTTPClient import ClientPolicy, ProviderHTTPClient

BIG_BYTES = 2 * 1024 * 1024
CAP = 1000
ROUTES = {
    "/small": (200, {"Content-Type": "text/plain"}, b"hello"),
    "/big": (200, {"Content-Type": "text/plain"}, b"x" * BIG_BYTES),
    "/hop": (302, {"Location": "/small"}, b""),
    "/to-metadata": (
        302,
        {"Location": "http://169.254.169.254/latest/meta-data/"},
        b"",
    ),
    "/loop": (302, {"Location": "/loop"}, b""),
    "/missing": (404, {"Content-Type": "text/plain"}, b"no such page"),
    "/busy": (429, {"Retry-After": "7"}, b"slow down"),
    "/json": (200, {"Content-Type": "application/json"}, b'{"a": 1}'),
    "/big-error": (404, {"Content-Type": "text/plain"}, b"x" * BIG_BYTES),
}


@pytest.fixture
def base(local_http_server) -> str:
    return str(local_http_server(ROUTES).base_url)


@pytest.fixture
def client() -> ProviderHTTPClient:
    return ProviderHTTPClient(policy=ClientPolicy(timeout=10), provider_name="fetch")


async def test_a_body(client, base):
    fetched = await client.fetch(f"{base}/small", max_bytes=CAP)
    assert fetched.body == b"hello" and not fetched.truncated
    assert fetched.content_type == "text/plain" and fetched.status == 200


async def test_the_cap_stops_reading(client, base):
    fetched = await client.fetch(f"{base}/big", max_bytes=CAP)
    assert len(fetched.body) == CAP and fetched.truncated


async def test_a_redirect_is_followed(client, base):
    fetched = await client.fetch(f"{base}/hop", max_bytes=CAP)
    assert fetched.url == f"{base}/small" and fetched.body == b"hello"


async def test_a_redirect_into_a_private_address_is_refused(client, base):
    with pytest.raises(InvalidInputExternalError, match="SSRF"):
        await client.fetch(f"{base}/to-metadata", max_bytes=CAP)


async def test_a_redirect_loop_ends(client, base):
    with pytest.raises(InvalidInputExternalError, match="redirected more than"):
        await client.fetch(f"{base}/loop", max_bytes=CAP, max_redirects=3)


async def test_an_error_status_is_typed(client, base):
    with pytest.raises(InvalidInputExternalError) as raised:
        await client.fetch(f"{base}/missing", max_bytes=CAP)
    assert raised.value.upstream_status == 404


async def test_a_rate_limit_carries_its_retry_after(client, base):
    with pytest.raises(RateLimitExternalError) as raised:
        await client.fetch(f"{base}/busy", max_bytes=CAP)
    assert raised.value.retry_after_seconds == 7


async def test_a_private_address_is_refused_without_an_allowance(
    client, local_http_server
):
    server = local_http_server(ROUTES, allow=False)
    with pytest.raises(InvalidInputExternalError, match="SSRF"):
        await client.fetch(f"{server.base_url}/small", max_bytes=CAP)


class Endless(httpx.AsyncByteStream):
    """A body that never ends; ``sent`` is how many chunks were taken."""

    def __init__(self, chunk: bytes, wait: float = 0) -> None:
        self.chunk, self.wait, self.sent = chunk, wait, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(self.wait)
            self.sent += 1
            yield self.chunk


def _answering(monkeypatch: pytest.MonkeyPatch, body: httpx.AsyncByteStream) -> None:
    made = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=body))
    )
    monkeypatch.setattr(module, "get_async_client", lambda policy: made)


async def test_a_capped_call_reads_an_answer_within_the_cap(client, base):
    assert await client.get(f"{base}/json", max_bytes=CAP) == {"a": 1}
    assert await client.get(f"{base}/small", max_bytes=5) == "hello"


async def test_a_capped_call_stops_at_the_cap(client, monkeypatch):
    body = Endless(b"x" * 100)
    _answering(monkeypatch, body)
    with pytest.raises(PermanentExternalError, match="over the 1000 bytes allowed"):
        await client.get("https://api.example/x", max_bytes=CAP)
    assert body.sent == CAP // 100 + 1


async def test_a_capped_call_has_one_deadline_for_the_whole_answer(client, monkeypatch):
    """Each wait is short; the answer as a whole never ends."""
    _answering(monkeypatch, Endless(b"x", wait=0.02))
    with pytest.raises(TransientExternalError, match="Timeout calling"):
        await client.get("https://api.example/x", max_bytes=10**6, deadline_ms=200)


async def test_a_long_refusal_is_still_a_refusal(client, base):
    with pytest.raises(InvalidInputExternalError) as raised:
        await client.get(f"{base}/big-error", max_bytes=CAP)
    assert raised.value.upstream_status == 404


async def test_a_capped_call_takes_no_compressed_answer(client, monkeypatch):
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["accept-encoding"])
        packed = gzip.compress(b"x" * BIG_BYTES)
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(packed)
        )

    made = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(module, "get_async_client", lambda policy: made)
    with pytest.raises(PermanentExternalError, match="compressed"):
        await client.get("https://api.example/x", max_bytes=10 * BIG_BYTES)
    assert asked == ["identity"]

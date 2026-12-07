# SPDX-License-Identifier: AGPL-3.0-or-later
"""Provider tests without the network: a stand-in upstream, and live calls
only when asked for.

A unit test that calls a third-party site tests that site: it fails when
the site answers 503 or is slow, and passes offline only by being skipped.
The old guard (an ``xfail`` unless a HEAD at collection time succeeded)
did both: every collection sent a request to every host it named, a 503
passed the probe and then failed the test, and offline nothing was
tested at all.

``stand_in`` answers every request an httpx client sends during the test
(each provider's ``http()`` client and any library built on httpx) from
routes the test declares; a request no route answers fails the test.
``live(url)`` marks a test that calls ``url`` for real: skipped, without
touching the network, unless ``ZEPHYREX_TEST_LIVE=1``."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator, List, Sequence, Tuple, Union

import httpx
import pytest

LIVE = "ZEPHYREX_TEST_LIVE"

Answer = Union[httpx.Response, Callable[[httpx.Request], httpx.Response]]


def live(url: str) -> pytest.MarkDecorator:
    """For a test that calls ``url`` for real: skipped unless ``LIVE`` is 1."""
    return pytest.mark.skipif(
        os.environ.get(LIVE) != "1", reason=f"calls {url}; set {LIVE}=1 to run"
    )


@dataclass(frozen=True)
class Refusal:
    """A platform refusing a bogus credential: ``call(provider_instance)``
    makes the request, and ``host`` answers it with ``status`` and ``body``
    (JSON unless a string), as the real platform does."""

    id: str
    host: str
    status: int
    body: Any
    call: Callable[[Any], Awaitable[Any]]

    def response(self) -> httpx.Response:
        if isinstance(self.body, str):
            return httpx.Response(self.status, text=self.body)
        return httpx.Response(
            self.status,
            content=json.dumps(self.body).encode(),
            headers={"Content-Type": "application/json"},
        )


def stood_in(refusals: Sequence[Refusal]) -> List[Any]:
    """``refusals`` as parameters for a test against their stand-ins."""
    return [pytest.param(refusal, id=refusal.id) for refusal in refusals]


def for_real(refusals: Sequence[Refusal]) -> List[Any]:
    """``refusals`` as parameters for a test against the real platforms,
    each opt-in (``live``)."""
    return [
        pytest.param(refusal, id=refusal.id, marks=live(f"https://{refusal.host}"))
        for refusal in refusals
    ]


class StandIn:
    """The upstreams of one test. ``on(host, answer, path=...)`` answers
    requests to ``host`` whose path starts with ``path`` (the longest
    match wins); ``seen`` holds every request sent."""

    def __init__(self) -> None:
        self.routes: List[Tuple[str, str, Answer]] = []
        self.seen: List[httpx.Request] = []
        self.unanswered: List[str] = []

    def on(self, host: str, answer: Answer, path: str = "") -> "StandIn":
        self.routes.append((host, path, answer))
        return self

    @property
    def hosts(self) -> List[str]:
        return [request.url.host for request in self.seen]

    def refusing(self, refusal: Refusal) -> "StandIn":
        return self.on(refusal.host, lambda _request: refusal.response())

    def to(self, host: str) -> List[httpx.Request]:
        return [request for request in self.seen if request.url.host == host]

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        found = [
            (len(path), answer)
            for host, path, answer in self.routes
            if request.url.host == host and request.url.path.startswith(path)
        ]
        if not found:
            where = f"{request.method} {request.url.host}{request.url.path}"
            self.unanswered.append(where)
            raise httpx.ConnectError(f"no stand-in answers {where}", request=request)
        answer = max(found, key=lambda match: match[0])[1]
        if callable(answer):
            response = answer(request)
        else:  # a fresh copy each time: a response is read once
            response = httpx.Response(
                answer.status_code, headers=answer.headers, content=answer.content
            )
        response.request = request
        return response


def carries(request: httpx.Request, secret: str) -> bool:
    """Whether ``request`` sends ``secret``: in a header (Basic credentials
    decoded), the URL or the body."""
    import base64

    for value in request.headers.values():
        if secret in value:
            return True
        scheme, _, encoded = value.partition(" ")
        if scheme.lower() == "basic":
            try:
                if secret in base64.b64decode(encoded).decode("utf-8", "replace"):
                    return True
            except ValueError:
                pass
    return secret in str(request.url) or secret.encode() in request.content


def _stand_in_for_httpx2(monkeypatch: pytest.MonkeyPatch, server: StandIn) -> None:
    """httpx2 (the httpx fork solana-py sends with) answered by ``server``
    too: its request recorded as an httpx one, the answer copied back."""
    try:
        import httpx2  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return

    async def handle_async(_transport: Any, request: Any) -> Any:
        body = await request.aread()
        answer = server.answer(
            httpx.Request(
                request.method,
                str(request.url),
                headers=list(request.headers.items()),
                content=body,
            )
        )
        return httpx2.Response(
            answer.status_code,
            headers=list(answer.headers.items()),
            content=answer.content,
        )

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle_async)


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[StandIn]:
    """Every request an httpx transport would send goes to a ``StandIn``;
    the test fails if one went unanswered."""
    from zephyrex.lib import ProviderHTTPClient as client

    server = StandIn()

    async def handle_async(_transport: Any, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return server.answer(request)

    def handle(_transport: Any, request: httpx.Request) -> httpx.Response:
        request.read()
        return server.answer(request)

    def clear_pools() -> None:
        # A client pooled by an earlier test keeps its connections.
        client._shared_clients.clear()
        client._shared_unbound_clients.clear()
        client._shared_sync_clients.clear()

    # Without a proxy the provider client checks addresses at connect, which
    # never happens here; through one it would look the host up first.
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    clear_pools()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    _stand_in_for_httpx2(monkeypatch, server)
    yield server
    clear_pools()
    if server.unanswered:
        pytest.fail(f"requests no stand-in answered: {server.unanswered}")

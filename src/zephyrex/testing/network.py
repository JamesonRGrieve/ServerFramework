# SPDX-License-Identifier: AGPL-3.0-or-later
"""Provider tests without the network: a stand-in upstream, and live calls
only when asked for.

A unit test that calls a third-party site tests that site: it fails when
the site answers 503 or is slow, and passes offline only by being skipped.
The old guard (an ``xfail`` unless a HEAD at collection time succeeded)
did both: every collection sent a request to every host it named, a 503
passed the probe and then failed the test, and offline nothing was
tested at all.

``stand_in`` answers every request an httpx, httpx2, requests or botocore
transport sends during the test (each provider's ``http()`` client and the
SDKs built on those) from routes the test declares; a request no route
answers fails the test. A client whose own transport class overrides the
send method, or another stack (aiohttp), bypasses it.
``live(url)`` marks a test that calls ``url`` for real: skipped, without
touching the network, unless ``ZEPHYREX_TEST_LIVE=1``."""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Sequence,
    Set,
    Tuple,
    Union,
)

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


def _under(name: str, host: str) -> bool:
    """``name`` is ``host`` or one of its subdomains."""
    return name == host or name.endswith(f".{host}")


class StandIn:
    """The upstreams of one test. ``on(host, answer, path=...)`` answers
    requests to ``host`` or its subdomains whose path starts with ``path``
    (the longest match wins); ``seen`` holds every request sent."""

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
        return [request for request in self.seen if _under(request.url.host, host)]

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        found = [
            (len(path), answer)
            for host, path, answer in self.routes
            if _under(request.url.host, host) and request.url.path.startswith(path)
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


def _as_httpx(method: str, url: str, headers: Any, body: Any) -> httpx.Request:
    """Another library's request as an httpx one, for ``StandIn.answer``."""
    if body is not None and not isinstance(body, (bytes, str)):
        body = body.read()
    if isinstance(body, str):
        body = body.encode()
    return httpx.Request(method, str(url), headers=list(headers.items()), content=body)


def _stand_in_for_httpx2(monkeypatch: pytest.MonkeyPatch, server: StandIn) -> None:
    """httpx2 (the httpx fork solana-py sends with), async and sync: the
    request recorded as an httpx one, the answer copied back."""
    try:
        import httpx2  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return

    def answer(request: Any, body: bytes) -> Any:
        try:
            found = server.answer(
                _as_httpx(request.method, request.url, request.headers, body)
            )
        except httpx.ConnectError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from exc
        return httpx2.Response(
            found.status_code,
            headers=list(found.headers.items()),
            content=found.content,
        )

    async def handle_async(_transport: Any, request: Any) -> Any:
        return answer(request, await request.aread())

    def handle(_transport: Any, request: Any) -> Any:
        return answer(request, request.read())

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle_async)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle)


def _stand_in_for_requests(monkeypatch: pytest.MonkeyPatch, server: StandIn) -> None:
    """requests (the Dropbox and Twilio SDKs send with it)."""
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from requests.structures import CaseInsensitiveDict
    except ImportError:
        return

    def send(_adapter: Any, request: Any, **_kwargs: Any) -> Any:
        try:
            found = server.answer(
                _as_httpx(request.method, request.url, request.headers, request.body)
            )
        except httpx.ConnectError as exc:
            raise requests.ConnectionError(str(exc), request=request) from exc
        response = requests.Response()
        response.status_code = found.status_code
        response.headers = CaseInsensitiveDict(found.headers.items())
        response._content = found.content
        response.url = request.url
        response.request = request
        response.reason = found.reason_phrase
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)


class _Stream:
    """A botocore response body: what ``AWSResponse.content`` reads."""

    def __init__(self, content: bytes) -> None:
        self._content = content

    def stream(self, *_args: Any, **_kwargs: Any) -> Iterator[bytes]:
        yield self._content


def _stand_in_for_botocore(monkeypatch: pytest.MonkeyPatch, server: StandIn) -> None:
    """botocore (boto3: S3, SNS)."""
    try:
        from botocore.awsrequest import AWSResponse
        from botocore.exceptions import EndpointConnectionError
        from botocore.httpsession import URLLib3Session
    except ImportError:
        return

    def send(_session: Any, request: Any) -> Any:
        try:
            found = server.answer(
                _as_httpx(request.method, request.url, request.headers, request.body)
            )
        except httpx.ConnectError as exc:
            raise EndpointConnectionError(endpoint_url=request.url) from exc
        return AWSResponse(
            request.url, found.status_code, dict(found.headers), _Stream(found.content)
        )

    monkeypatch.setattr(URLLib3Session, "send", send)


def _close(pooled: Any, loop: Any) -> None:
    """Close a pooled async client, on its own loop when that loop can
    still run; best effort, since a closed loop's sockets may be gone."""
    import asyncio

    try:
        if loop is not None and not loop.is_closed() and not loop.is_running():
            loop.run_until_complete(pooled.aclose())
        elif loop is None or loop.is_closed():
            asyncio.run(pooled.aclose())
        else:  # its loop runs elsewhere (a test server's thread): close it there
            asyncio.run_coroutine_threadsafe(pooled.aclose(), loop)
    except Exception:  # noqa: BLE001 - closing is best effort
        pass


def close_pools() -> None:
    """Close and drop the provider HTTP clients pooled so far: a client an
    earlier test pooled keeps its connections (and a ResourceWarning until
    collected), and it would not pass the stand-in's patched transports
    any differently."""
    from zephyrex.lib import ProviderHTTPClient as client

    for sync_client in list(client._shared_sync_clients.values()):
        sync_client.close()
    client._shared_sync_clients.clear()
    pools: List[Tuple[Any, Dict[Any, Any]]] = [(None, client._shared_unbound_clients)]
    pools += list(client._shared_clients.items())
    for loop, pool in pools:
        for pooled in list(pool.values()):
            _close(pooled, loop)
        pool.clear()
    client._shared_clients.clear()


# What a stand-in host resolves to for the SSRF guard's request-time check:
# a public address (RFC 7526's retired 6to4 relay, on no blocked list), so
# the check passes as it would for the real host. Nothing connects to it:
# the transports are stood in, and the offline guard would refuse it.
STAND_IN_ADDRESS = "192.88.99.1"


def _stand_in_for_lookups(monkeypatch: pytest.MonkeyPatch, server: StandIn) -> None:
    """The guard's check of a URL looks its host up before the request
    leaves, even when a stand-in will answer it: a real DNS query from a
    test (2026-12-08). A host a route of ``server`` covers resolves to
    :data:`STAND_IN_ADDRESS` instead; any other name, a test's own resolver
    included, is looked up as before."""
    import socket

    from zephyrex.lib import ProviderHTTPClient as guard

    real, real_async = guard._resolve, guard._resolve_async

    def stood_in(host: str, port: int) -> Any:
        # The guard lowercases the host; a route may be written with capitals.
        name = host.lower()
        if any(
            _under(name, routed.lower()) for routed, _path, _answer in server.routes
        ):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (STAND_IN_ADDRESS, port))
            ]
        return None

    def resolve(host: str, port: int) -> Any:
        return stood_in(host, port) or real(host, port)

    async def resolve_async(host: str, port: int) -> Any:
        return stood_in(host, port) or await real_async(host, port)

    monkeypatch.setattr(guard, "_resolve", resolve)
    monkeypatch.setattr(guard, "_resolve_async", resolve_async)


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[StandIn]:
    """Every request an httpx, httpx2, requests or botocore transport would
    send goes to a ``StandIn``; the test fails if one went unanswered.

    Not covered: a client with its own transport class overriding
    ``handle_request``/``handle_async_request`` (or ``send``), and other
    stacks (aiohttp: web3, the Azure SDK). Stand in for those at the
    library's own request method."""
    server = StandIn()

    async def handle_async(_transport: Any, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return server.answer(request)

    def handle(_transport: Any, request: httpx.Request) -> httpx.Response:
        request.read()
        return server.answer(request)

    # Without a proxy the provider client checks addresses at connect, which
    # never happens here; through one it would look the host up first.
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    close_pools()
    _stand_in_for_lookups(monkeypatch, server)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    _stand_in_for_httpx2(monkeypatch, server)
    _stand_in_for_requests(monkeypatch, server)
    _stand_in_for_botocore(monkeypatch, server)
    yield server
    close_pools()
    if server.unanswered:
        pytest.fail(f"requests no stand-in answered: {server.unanswered}")


# ---------------------------------------------------------------------------
# Offline by default: a connection that escapes to the network fails the test
# ---------------------------------------------------------------------------


class LiveCallEscaped(ConnectionRefusedError):
    """A test connected beyond this machine without ``ZEPHYREX_TEST_LIVE=1``.

    A ``ConnectionRefusedError``, so the code under test meets it as it
    would meet an unreachable host; the test then fails at teardown whatever
    that code did with it (a provider that turns every error into a result
    would otherwise hide it)."""


def _is_local(family: int, address: Any) -> bool:
    """Whether ``address`` (as ``socket.connect`` takes it) is this machine:
    a Unix socket, a loopback address or ``localhost``."""
    import ipaddress
    import socket

    if family == getattr(socket, "AF_UNIX", None):
        return True
    if not isinstance(address, tuple) or not address:
        return True  # not an internet address
    host = str(address[0])
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:  # a name: connect() would look it up
        return False


_SENTRY_WORKER = "sentry-sdk.BackgroundWorker"
# A hang bound, not a speed: a closed worker ends well inside it.
_SENTRY_WORKER_BOUND = 30.0


def _sentry_workers() -> Set[threading.Thread]:
    """The live threads of sentry-sdk's transports."""
    return {t for t in threading.enumerate() if t.name == _SENTRY_WORKER}


def _sentry_client() -> Any:
    """The current Sentry client, or None when sentry-sdk was never imported
    (the guard does not import it)."""
    sdk = sys.modules.get("sentry_sdk")
    return sdk.get_client() if sdk is not None else None


def _fail_on_new_sentry_workers(
    before: Set[threading.Thread], client_before: Any
) -> None:
    """Fail a test that leaves a Sentry client running. Its BackgroundWorker
    outlives the test and sends whatever later, unrelated tests log as an
    error, so they make the outside connections (2026-12-08: a reporter test
    left one, and the guard caught its sends in other tests). The worker
    starts on the first event, so a client that sent nothing yet is caught
    by being new and holding a transport. ``close()`` stops a worker only
    after a terminator reaches it, which on a loaded runner can take a while,
    so the wait shows that a new worker ends, not how fast: a second, then up to
    ``_SENTRY_WORKER_BOUND`` seconds before calling it leaked (SF Tests)."""
    client = _sentry_client()
    # Only a client with a transport (a DSN) can send; sentry-sdk 3 counts
    # any real client as active, one built without a DSN included.
    left = (
        client is not client_before and getattr(client, "transport", None) is not None
    )
    for thread in _sentry_workers() - before:
        thread.join(timeout=1.0)
        if thread.is_alive():
            thread.join(timeout=_SENTRY_WORKER_BOUND)
        left = left or thread.is_alive()
    if left:
        pytest.fail(
            "the test left a Sentry client running: close it and restore the "
            "previous one (sentry_sdk.get_client().close(timeout=0); "
            "sentry_sdk.get_global_scope().set_client(saved))"
        )


@pytest.fixture
def offline() -> Iterator[List[Any]]:
    """Unless ``ZEPHYREX_TEST_LIVE=1``, a connection beyond this machine
    raises :class:`LiveCallEscaped` and fails the test at teardown. Yields
    the escaped addresses. The root conftest applies it to every test;
    ``@live`` tests run only with the flag set, when it stands aside.

    It patches with its own ``MonkeyPatch``, never the test's: requesting
    the shared ``monkeypatch`` fixture from an autouse fixture would set it
    up before the module's own autouse fixtures, so it would be undone
    after them, and their teardown would still see the test's patches."""
    import socket

    escaped: List[Any] = []
    workers_before, client_before = _sentry_workers(), _sentry_client()
    if os.environ.get(LIVE) == "1":
        yield escaped
        _fail_on_new_sentry_workers(workers_before, client_before)
        return
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def refuse(sock: socket.socket, address: Any) -> None:
        if not _is_local(sock.family, address):
            escaped.append(address)
            raise LiveCallEscaped(
                f"test connected to {address!r}; set {LIVE}=1 for a live test"
            )

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        refuse(sock, address)
        connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        refuse(sock, address)
        return connect_ex(sock, address)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", guarded_connect)
        patch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
        yield escaped
    if escaped:
        pytest.fail(f"connections beyond this machine without {LIVE}=1: {escaped}")
    _fail_on_new_sentry_workers(workers_before, client_before)

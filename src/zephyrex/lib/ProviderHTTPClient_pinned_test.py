# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pooled clients connect only to addresses checked at connect time.

A host checked by one lookup and connected to by another can be answered
differently each time (DNS rebinding): public for the check, private for
the connect. These tests answer a name differently on each lookup and show
the socket goes only where the check looked, that a private answer is
refused at connect, that TLS still verifies against the host name, and that
a request on a kept-alive connection pays no lookup at all."""

from __future__ import annotations

import asyncio
import http.server
import ipaddress
import socket
import threading
from typing import Any, Dict, List

import httpcore
import httpx
import pytest

from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
)
from zephyrex.lib import ProviderHTTPClient as module
from zephyrex.lib.ProviderHTTPClient import (
    ClientPolicy,
    ProviderHTTPClient,
    ProviderHTTPClientSync,
    _shared_clients,
    _shared_sync_clients,
    _shared_unbound_clients,
    pinned_async_transport,
    pinned_async_transport2,
)

# A documentation range, made "public" for these tests by taking it off the
# blocked list: nothing answers there, so a connection to it goes nowhere.
PUBLIC = "203.0.113.7"
JSON = {"Content-Type": "application/json"}
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
# A Resolver answer: this lookup fails.
FAILS = "lookup fails"


@pytest.fixture(autouse=True)
def guarded(monkeypatch):
    """The guard on, no proxy, TEST-NET-3 counted as public, fresh pools."""
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(
        module,
        "_BLOCKED_V4_NETWORKS",
        tuple(
            net
            for net in module._BLOCKED_V4_NETWORKS
            if net != ipaddress.IPv4Network("203.0.113.0/24")
        ),
    )
    for pool in (_shared_clients, _shared_unbound_clients, _shared_sync_clients):
        pool.clear()
    yield
    for pool in (_shared_clients, _shared_unbound_clients, _shared_sync_clients):
        pool.clear()


class Resolver:
    """A name server for ``*.test`` hosts that answers each lookup from a
    script (the last answer repeats), counting the lookups; other names go
    to the real resolver."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: Dict[str, List[str]]):
        self.answers = answers
        self.lookups: Dict[str, int] = {}
        real_async = asyncio.BaseEventLoop.getaddrinfo
        real_sync = socket.getaddrinfo
        resolver = self

        async def loop_getaddrinfo(loop: Any, host: Any, port: Any, *a: Any, **k: Any):
            if isinstance(host, str) and host in resolver.answers:
                return resolver.answer(host, port)
            return await real_async(loop, host, port, *a, **k)

        def sync_getaddrinfo(host: Any, port: Any, *a: Any, **k: Any):
            if isinstance(host, str) and host in resolver.answers:
                return resolver.answer(host, port)
            return real_sync(host, port, *a, **k)

        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", loop_getaddrinfo)
        monkeypatch.setattr(socket, "getaddrinfo", sync_getaddrinfo)

    def answer(self, host: str, port: Any) -> List[Any]:
        count = self.lookups.get(host, 0)
        self.lookups[host] = count + 1
        script = self.answers[host]
        address = script[min(count, len(script) - 1)]
        if address == FAILS:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, int(port)))]


def unblock_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        module,
        "_BLOCKED_V4_NETWORKS",
        tuple(
            net
            for net in module._BLOCKED_V4_NETWORKS
            if net != ipaddress.IPv4Network("127.0.0.0/8")
        ),
    )


async def get(url: str, sync: bool) -> Any:
    policy = ClientPolicy(timeout=1.0, max_retries=0)
    if sync:
        return await asyncio.to_thread(ProviderHTTPClientSync(policy=policy).get, url)
    return await ProviderHTTPClient(policy=policy).get(url)


@pytest.mark.parametrize("sync", [False, True], ids=["async", "sync"])
async def test_a_name_rebound_after_the_check_never_reaches_the_private_address(
    monkeypatch, local_http_server, sync, offline
):
    """Public for every check, loopback for any lookup after them: the
    socket goes to the public address the check saw, never to loopback.
    The test guard refuses that connect before anything leaves; its record
    names the address."""
    server = local_http_server({"/": (200, JSON, b"{}")}, allow=False)
    port = server.base_url.rsplit(":", 1)[1]
    Resolver(monkeypatch, {"rebind.test": [PUBLIC, PUBLIC, "127.0.0.1"]})
    try:
        with pytest.raises(BaseExternalError):
            await get(f"http://rebind.test:{port}/", sync)
        assert server.requests == []
        assert offline and {address[0] for address in offline} == {PUBLIC}
    finally:
        offline.clear()  # the refused connect was this test's to make


@pytest.mark.parametrize("sync", [False, True], ids=["async", "sync"])
async def test_a_lookup_failing_at_the_check_then_answering_loopback_is_refused(
    monkeypatch, local_http_server, sync
):
    """``validate_outbound_url`` lets a name that does not resolve through
    (best effort: the request then fails on its own), so a name that fails
    the check's lookup and answers loopback to the next one (split-horizon
    DNS, or a rebinding timed to the check) must be stopped by the client:
    its connect resolves once more and checks that answer. Every caller of
    the request-time check connects through a pinned client (2026-12-08)."""
    server = local_http_server({"/": (200, JSON, b"{}")}, allow=False)
    port = server.base_url.rsplit(":", 1)[1]
    resolver = Resolver(monkeypatch, {"split.test": [FAILS, "127.0.0.1"]})
    url = f"http://split.test:{port}/"
    if sync:
        module.validate_outbound_url(url)
    else:
        await module.validate_outbound_url_async(url)
    assert resolver.lookups == {"split.test": 1}, "the check looked the name up"
    with pytest.raises(InvalidInputExternalError, match="blocked address"):
        await get(url, sync)
    assert server.requests == []
    assert resolver.lookups == {"split.test": 2}, "the connect looked it up again"


@pytest.mark.parametrize("sync", [False, True], ids=["async", "sync"])
async def test_a_name_answering_a_private_address_is_refused_at_connect(
    monkeypatch, local_http_server, sync
):
    server = local_http_server({"/": (200, JSON, b"{}")}, allow=False)
    port = server.base_url.rsplit(":", 1)[1]
    Resolver(monkeypatch, {"private.test": ["127.0.0.1"]})
    with pytest.raises(InvalidInputExternalError, match="blocked address"):
        await get(f"http://private.test:{port}/", sync)
    assert server.requests == []


async def test_the_httpx2_transport_is_refused_a_private_address_at_connect(
    monkeypatch, local_http_server
):
    """pinned_async_transport2, the same pool on the httpx2 and httpcore2
    forks (the MCP SDK's and solana-py's clients), checks at connect too."""
    httpx2 = pytest.importorskip("httpx2")
    httpcore2 = pytest.importorskip("httpcore2")
    server = local_http_server({"/": (200, JSON, b"{}")}, allow=False)
    port = server.base_url.rsplit(":", 1)[1]
    Resolver(monkeypatch, {"private.test": ["127.0.0.1"]})
    async with httpx2.AsyncClient(
        transport=pinned_async_transport2(httpx2, httpcore2),
        trust_env=False,
        timeout=1.0,
    ) as client:
        with pytest.raises(Exception, match="blocked address"):
            await client.get(f"http://private.test:{port}/")
    assert server.requests == []


async def test_one_answer_holding_a_private_address_refuses_them_all(monkeypatch):
    Resolver(monkeypatch, {"mixed.test": [PUBLIC]})
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80)),
    ]
    with pytest.raises(module.SSRFGuardError):
        module._checked("mixed.test", infos)


class KeepAlive(http.server.BaseHTTPRequestHandler):
    """Answers HTTP/1.1 with a length, so a client keeps the connection."""

    protocol_version = "HTTP/1.1"
    connections: List[Any] = []
    requests = 0

    def setup(self) -> None:
        super().setup()
        KeepAlive.connections.append(self.client_address)

    def do_GET(self) -> None:
        KeepAlive.requests += 1
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args: object) -> None:
        pass


async def test_a_kept_alive_connection_pays_one_lookup(monkeypatch):
    """Two requests to one origin over one kept-alive connection: one
    lookup, at the one connect (the old path looked the host up twice per
    request and again to connect)."""
    unblock_loopback(monkeypatch)
    monkeypatch.setattr(KeepAlive, "connections", [])
    monkeypatch.setattr(KeepAlive, "requests", 0)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeepAlive)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        resolver = Resolver(monkeypatch, {"count.test": ["127.0.0.1"]})
        client = ProviderHTTPClient(policy=ClientPolicy(timeout=5.0))
        await client.get(f"http://count.test:{port}/a")
        await client.get(f"http://count.test:{port}/a")
    finally:
        server.shutdown()
        server.server_close()
    assert KeepAlive.requests == 2
    assert len(KeepAlive.connections) == 1  # The second request reused it.
    assert resolver.lookups == {"count.test": 1}


class Handshake(Exception):
    """Where the fake stream stops: at the TLS handshake."""


class RecordingStream(httpcore.AsyncNetworkStream):
    def __init__(self, seen: Dict[str, Any]) -> None:
        self.seen = seen

    async def start_tls(
        self, ssl_context: Any, server_hostname: Any = None, timeout: Any = None
    ) -> Any:
        self.seen["server_hostname"] = server_hostname
        self.seen["check_hostname"] = ssl_context.check_hostname
        raise Handshake()

    async def read(self, max_bytes: int, timeout: Any = None) -> bytes:
        return b""

    async def write(self, buffer: bytes, timeout: Any = None) -> None:
        return None

    async def aclose(self) -> None:
        return None


class RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, seen: Dict[str, Any]) -> None:
        self.seen = seen

    async def connect_tcp(self, host: str, port: int, *a: Any, **k: Any) -> Any:
        self.seen["connected_to"] = host
        return RecordingStream(self.seen)


async def test_tls_verifies_the_host_name_on_a_pinned_address(monkeypatch):
    Resolver(monkeypatch, {"tls.test": [PUBLIC]})
    seen: Dict[str, Any] = {}
    transport = pinned_async_transport()
    transport._pool._network_backend._inner = RecordingBackend(seen)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(Handshake):
            await client.get("https://tls.test/")
    assert seen == {
        "connected_to": PUBLIC,
        "server_hostname": "tls.test",
        "check_hostname": True,
    }


@pytest.mark.parametrize(
    "stock, pinned, pool, backend",
    [
        (
            httpx.AsyncHTTPTransport,
            pinned_async_transport,
            httpcore.AsyncConnectionPool,
            module._CheckedAsyncBackend,
        ),
        (
            httpx.HTTPTransport,
            module.pinned_sync_transport,
            httpcore.ConnectionPool,
            module._CheckedSyncBackend,
        ),
    ],
    ids=["async", "sync"],
)
def test_the_pinned_transport_replaces_the_pool_httpx_sends_through(
    stock, pinned, pool, backend
):
    """The pinning rests on httpx and httpcore internals: httpx's transport
    sends through its ``_pool``, and the pool connects through its
    ``_network_backend``. If either is renamed, the replacement would sit
    beside the real pool unused and every connection would go unchecked, so
    an httpx or httpcore bump that moves them fails here by name."""
    assert "_pool" in vars(stock()), "httpx's transport no longer keeps _pool"
    transport = pinned()
    assert isinstance(transport._pool, pool)
    assert isinstance(transport._pool._network_backend, backend)


def test_a_client_behind_a_proxy_is_not_pinned(monkeypatch):
    """The proxy resolves the host, so the request-time check stands."""
    assert module._pins(ClientPolicy())
    assert not module._pins(ClientPolicy(egress_proxy="http://proxy.internal:3128"))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    assert not module._pins(ClientPolicy())


async def test_an_operator_trusted_host_connects_unchecked(
    monkeypatch, local_http_server
):
    server = local_http_server({"/": (200, JSON, b"{}")})
    assert await ProviderHTTPClient().get(f"{server.base_url}/") == {}
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "url", ["http://localhost:6379", "http://LOCALHOST/x", "http://db.localhost/"]
)
def test_a_loopback_name_is_refused_without_a_lookup(monkeypatch, url):
    """``localhost`` is the loopback by definition: refused before any lookup,
    so a client that connects lazily never takes it."""
    # Were it looked up, it would answer a public address and pass.
    resolver = Resolver(monkeypatch, {"localhost": [PUBLIC], "db.localhost": [PUBLIC]})
    with pytest.raises(module.SSRFGuardError, match="loopback"):
        module.refuse_statically(url)
    assert resolver.lookups == {}


def test_the_operator_may_still_allow_localhost(monkeypatch):
    monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", "localhost:6379")
    module.refuse_statically("http://localhost:6379")


@pytest.mark.parametrize("sync", [False, True])
async def test_an_empty_check_connects_nowhere(monkeypatch, sync):
    """A check answering no address never falls back to the name itself
    (``None``, unchecked, is the only answer that connects by name)."""
    monkeypatch.setattr(module, "checked_addresses", lambda host, port: [])

    async def none_async(host: str, port: int) -> List[str]:
        return []

    monkeypatch.setattr(module, "checked_addresses_async", none_async)
    if sync:
        with pytest.raises(httpcore.ConnectError, match="no address"):
            module._CheckedSyncBackend().connect_tcp("localhost", 1)
        with pytest.raises(OSError, match="no address"):
            module.pinned_socket("localhost", 1)
    else:
        backend = module._CheckedAsyncBackend(core=httpcore)
        with pytest.raises(httpcore.ConnectError, match="no address"):
            await backend.connect_tcp("localhost", 1)


def test_a_trusted_localhost_still_passes():
    """The operator's configuration naming localhost (``trusted_hosts``,
    as for an identity provider's issuer) passes as before."""
    with module.trusted_hosts("localhost"):
        module.refuse_statically("http://localhost:8080/realms/x")


def test_a_loopback_name_was_already_refused_by_its_address(monkeypatch):
    """No regression for the HTTP clients: unallowed, localhost resolved to
    the loopback and was refused at the full check before; it still is."""
    with pytest.raises(module.SSRFGuardError):
        module.validate_outbound_url("http://127.0.0.1:8080/")

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's or team's Valkey connects only to checked addresses.

``rebind.test`` answers a blocking lookup (the old check) a harmless
address and the event loop's lookup (the connect) loopback: the old code
checked the one and connected to the other, reaching the server's own
network. A loopback listener counts every connection it is offered."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import threading
import time
from typing import Any, Iterator, List

import pytest

from zephyrex.extensions.database_memory.PRV_Valkey import (
    PRV_Valkey,
    _pinned_connection,
)
from zephyrex.lib import ProviderHTTPClient as guard

HARMLESS = "127.0.0.2"


class Listener:
    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.accepted = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            connection.close()

    def seen(self, at_least: int = 1, timeout: float = 2.0) -> int:
        """The connections accepted, once ``at_least`` are or ``timeout``
        passes: a client's connect completes in the kernel before this
        thread's accept() returns, so the count lags it."""
        deadline = time.monotonic() + timeout
        while self.accepted < at_least and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.accepted


@pytest.fixture
def listener() -> Iterator[Listener]:
    served = Listener()
    yield served
    served.server.close()


def without(networks: Any, removed: str) -> tuple:
    cut = ipaddress.ip_network(removed)
    kept: List[Any] = []
    for net in networks:
        if net.subnet_of(cut):  # A piece of an earlier cut, inside this one.
            continue
        kept.extend(net.address_exclude(cut) if cut.subnet_of(net) else [net])
    return tuple(kept)


class UserInstance:
    scope = "user"

    def __init__(self, url: str) -> None:
        self.api_key = url


@pytest.fixture(autouse=True)
def guarded(monkeypatch) -> Iterator[None]:
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        without(guard._BLOCKED_V4_NETWORKS, f"{HARMLESS}/32"),
    )
    monkeypatch.setattr(PRV_Valkey, "_connections", {})
    yield


def resolving(monkeypatch, name: str, checked: str, connected: str) -> None:
    """``name`` answers ``checked`` to a blocking lookup and ``connected``
    to the event loop's."""
    real_sync, real_loop = socket.getaddrinfo, asyncio.BaseEventLoop.getaddrinfo

    def answer(address: str, port: Any) -> List[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, int(port)))]

    def sync_lookup(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        return answer(checked, port) if host == name else real_sync(host, port, *a, **k)

    async def loop_lookup(loop: Any, host: Any, port: Any, *a: Any, **k: Any) -> Any:
        if host == name:
            return answer(connected, port)
        return await real_loop(loop, host, port, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", sync_lookup)
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", loop_lookup)


async def test_a_rebinding_name_never_reaches_loopback(listener, monkeypatch):
    resolving(monkeypatch, "rebind.test", HARMLESS, "127.0.0.1")
    client = PRV_Valkey.connect(UserInstance(f"redis://rebind.test:{listener.port}/0"))
    try:
        with pytest.raises(Exception, match="blocked address"):
            await client.ping()
    finally:
        await client.aclose()
    assert listener.seen(timeout=0.3) == 0


async def test_a_checked_name_is_connected_at_its_checked_address(
    listener, monkeypatch
):
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        without(guard._BLOCKED_V4_NETWORKS, "127.0.0.0/8"),
    )
    resolving(monkeypatch, "pinned.test", "127.0.0.1", "127.0.0.1")
    client = PRV_Valkey.connect(UserInstance(f"redis://pinned.test:{listener.port}/0"))
    try:
        with pytest.raises(Exception):
            await client.ping()  # The listener hangs up: no Valkey there.
    finally:
        await client.aclose()
    assert listener.seen() >= 1


def test_tls_names_the_host_on_a_pinned_address():
    from redis.asyncio.connection import Connection, SSLConnection

    secure = _pinned_connection(SSLConnection)(host="tls.test", port=6380)
    secure._address = "203.0.113.7"
    arguments = secure._connection_arguments()
    assert arguments["host"] == "203.0.113.7"
    assert arguments["server_hostname"] == "tls.test"
    plain = _pinned_connection(Connection)(host="plain.test", port=6379)
    plain._address = "203.0.113.7"
    assert "server_hostname" not in plain._connection_arguments()


def test_the_operators_valkey_is_not_pinned(monkeypatch):
    class Operator:
        scope = "root"
        api_key = "redis://valkey.internal:6379/0"

    client = PRV_Valkey.connect(Operator())
    assert not client.connection_pool.connection_class.__name__.startswith("Pinned")


@pytest.mark.parametrize("scope", ["root", "system"])
@pytest.mark.parametrize(
    "url", ["redis://localhost:6379/0", "redis://valkey.localhost:6379/0"]
)
def test_the_operators_valkey_on_localhost_still_connects(scope, url):
    scope_name = scope
    """A co-located Valkey is the usual operator deployment: the static
    localhost refusal is a user's or team's only."""

    class Operator:
        api_key = url
        scope = scope_name

    assert PRV_Valkey._resolve_url(Operator()) == url
    client = PRV_Valkey.connect(Operator())
    assert client.connection_pool.connection_kwargs["host"].endswith("localhost")
    assert not client.connection_pool.connection_class.__name__.startswith("Pinned")


@pytest.mark.parametrize("scope", ["user", "team"])
def test_a_users_valkey_on_localhost_is_refused(scope):
    from zephyrex.extensions.ExternalErrors import InvalidInputExternalError

    scope_name = scope

    class User:
        api_key = "redis://localhost:6379/0"
        scope = scope_name

    with pytest.raises(InvalidInputExternalError, match="loopback"):
        PRV_Valkey._resolve_url(User())

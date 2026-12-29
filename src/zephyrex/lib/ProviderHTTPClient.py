# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Shared outbound HTTP client for providers (Item 31).

Wraps `httpx.AsyncClient` (and `httpx.Client` for sync providers) and
applies the cross-cutting outbound pipeline in this order:

1. trace propagation (W3C `traceparent` from a context-var if present)
2. authentication strategy invocation (`AuthStrategy.headers_for/params_for/body_modifier`)
3. idempotency-key injection (`Idempotency-Key` header when supplied)
4. rate-limit token acquisition (delegates to a `TokenBucket` if attached)
5. timeout (per-call `deadline_ms` overrides the policy default)
6. send via `httpx`
7. response-class detection -> typed `BaseExternalError` subclass
8. `Retry-After` header parsing
9. log redaction (`Credentials.redact`) on emitted error/info messages

Connection pooling is shared per `ClientPolicy` key (so providers with
identical policy share the same underlying `httpx.AsyncClient`).

For SDK-wrapped providers, the SDK MUST accept a custom transport;
otherwise this client only covers the raw-HTTP code path. Document the
SDK-specific limitations in the provider's `PRV.X.md`.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import ipaddress
import logging
import os
import re
import socket
import ssl
import weakref
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    Type,
    Union,
)
from urllib.parse import urljoin, urlparse
from urllib.request import getproxies

import httpcore
import httpx
from pydantic import BaseModel

from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    PermanentExternalError,
    RateLimitExternalError,
    TransientExternalError,
    map_upstream_status,
)
from zephyrex.extensions.AuthStrategy import AuthStrategy
from zephyrex.extensions.RateLimit import TokenBucket, parse_retry_after
from zephyrex.lib.Credentials import redact as _redact_secret

# ----- SSRF guard -----------------------------------------------------------
#
# H-2 — outbound HTTP must refuse internal/loopback/link-local destinations
# unless the operator explicitly allowlists them. The default deny-list
# covers RFC1918 private space, loopback, link-local (incl. cloud IMDS at
# 169.254.169.254), CGNAT, multicast, the IPv4 broadcast, and the IPv6
# equivalents. Operators expand the allowlist via ``EGRESS_ALLOWED_HOSTS``
# (comma-separated host[:port] entries — exact host match) when a provider
# legitimately addresses an internal endpoint (mirrored upstream, in-cluster
# proxy, etc.).
#
# The default policy also restricts the URL scheme to ``http``/``https``;
# ``file://``, ``gopher://``, etc. would otherwise let an attacker who
# influences a provider URL pivot into local files or smuggle SMTP via
# gopher.


_SSRF_DEFAULT_DISABLED_ENV = "DISABLE_SSRF_GUARD"

# Networks rejected by default for outbound traffic.
_BLOCKED_V4_NETWORKS: Tuple[ipaddress.IPv4Network, ...] = tuple(
    ipaddress.IPv4Network(net)
    for net in (
        "0.0.0.0/8",  # current network / "this host"
        "10.0.0.0/8",  # RFC1918
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local (IMDS lives here)
        "172.16.0.0/12",  # RFC1918
        "192.0.0.0/24",  # IETF protocol assignments
        "192.0.2.0/24",  # TEST-NET-1
        "192.168.0.0/16",  # RFC1918
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",  # TEST-NET-2
        "203.0.113.0/24",  # TEST-NET-3
        "100.64.0.0/10",  # CGNAT
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved
        "255.255.255.255/32",  # broadcast
    )
)
_BLOCKED_V6_NETWORKS: Tuple[ipaddress.IPv6Network, ...] = tuple(
    ipaddress.IPv6Network(net)
    for net in (
        "::1/128",  # loopback
        "::/128",  # unspecified
        "::ffff:0:0/96",  # IPv4-mapped (covers v4 blocks via mapping)
        "fc00::/7",  # ULA
        "fe80::/10",  # link-local
        "ff00::/8",  # multicast
        "100::/64",  # RFC 6666 discard prefix
    )
)


class SSRFGuardError(ValueError):
    """Raised when an outbound URL targets a blocked destination (H-2)."""


def _where(url: str) -> str:
    """The scheme, host and port of ``url``: what a failure message may
    name. The rest can carry a secret: credentials in the URL, a path (a
    Telegram bot token is a path segment) or a query (API keys travel as
    parameters)."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return "<url>"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    # Never the netloc whole: its user:password@ part is a credential too.
    return f"{parsed.scheme}://{host}" + (f":{port}" if port else "")


_PATH_SAFE = re.compile(r"^[A-Za-z0-9_.:@+=-]+$")


def path_segment(value: str, what: str) -> str:
    """``value`` as one URL path segment (an id), refused otherwise: it is
    interpolated into a path, where ``../x`` would reach another endpoint."""
    if not _PATH_SAFE.match(value) or set(value) == {"."}:
        raise InvalidInputExternalError(f"{what} {value!r} is not a valid id")
    return value


def _allowed_hosts() -> List[str]:
    raw = (os.environ.get("EGRESS_ALLOWED_HOSTS") or "").strip()
    if not raw:
        return []
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def is_egress_allow_listed(host: Optional[str], port: Optional[int] = None) -> bool:
    """Whether the operator listed ``host`` (or ``host:port``) in
    EGRESS_ALLOWED_HOSTS: the one reading of that list for a caller that
    must decide something else by it (a plain-HTTP fetch it would
    otherwise refuse)."""
    if not host:
        return False
    names = {host.lower()} | ({f"{host.lower()}:{port}"} if port else set())
    return bool(names & set(_allowed_hosts()))


def _ip_is_blocked(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        for net in _BLOCKED_V4_NETWORKS:
            if ip in net:
                return True
        return False
    for net in _BLOCKED_V6_NETWORKS:  # type: ignore[assignment]
        if ip in net:
            return True
    return False


# Hosts the operator's configuration names (an identity provider's issuer)
# that the guard lets through for the current block, as EGRESS_ALLOWED_HOSTS
# does everywhere: an OIDC issuer on the private network failed every sign-in
# until each app named it in EGRESS_ALLOWED_HOSTS (Practice Interview,
# Chronos, Zephyreader, 2026-12-03).
_trusted_hosts: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "zephyrex_trusted_outbound_hosts", default=frozenset()
)


@contextlib.contextmanager
def trusted_hosts(*hosts: str) -> Iterator[None]:
    """Within the block, the guard lets requests to ``hosts`` (``host`` or
    ``host:port``) through whatever they resolve to. Only for hosts the
    operator configured, never one a user supplied."""
    names = frozenset(h.lower() for h in hosts if h)
    token = _trusted_hosts.set(_trusted_hosts.get() | names)
    try:
        yield
    finally:
        try:
            _trusted_hosts.reset(token)
        except ValueError:
            # A stream's generator closed by a finalizer runs in another
            # context, which never held this trust: nothing to undo there.
            pass


def _outbound_host_to_resolve(url: str) -> Optional[Tuple[str, int]]:
    """Every check of :func:`validate_outbound_url` short of DNS: raises
    :class:`SSRFGuardError` on a refused URL, returns None when the URL is
    settled without a lookup, else the ``(host, port)`` to resolve."""
    if os.environ.get(_SSRF_DEFAULT_DISABLED_ENV, "").lower() in ("1", "true", "yes"):
        return None
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFGuardError(
            f"Refusing outbound URL {_where(url)!r}: scheme {scheme!r} not in {{http, https}}"
        )
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise SSRFGuardError(
            f"Refusing outbound URL {_where(url)!r}: embedded credentials / userinfo not allowed"
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise SSRFGuardError(f"Refusing outbound URL {_where(url)!r}: missing host")
    port = parsed.port
    allow_key_with_port = f"{host}:{port}" if port else host
    allow = _allowed_hosts()
    if host in allow or allow_key_with_port in allow:
        return None
    trusted = _trusted_hosts.get()
    if host in trusted or allow_key_with_port in trusted:
        return None

    # A name that is loopback by definition (RFC 6761) needs no lookup to
    # refuse: a lazy client (Valkey's) would otherwise take it and fail only
    # at its first command.
    if host == "localhost" or host.endswith(".localhost"):
        raise SSRFGuardError(
            f"Refusing outbound URL {_where(url)!r}: {host!r} is the loopback"
        )
    # Literal-IP fast path.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host, port or 80
    if _ip_is_blocked(host):
        raise SSRFGuardError(
            f"Refusing outbound URL {_where(url)!r}: literal IP {host} in "
            "blocked network range"
        )
    return None


def _refuse_blocked_addresses(url: str, host: str, infos: Any) -> None:
    for info in infos:
        addr = info[4][0]
        if _ip_is_blocked(addr):
            raise SSRFGuardError(
                f"Refusing outbound URL {_where(url)!r}: host {host!r} resolves to "
                f"blocked address {addr}; if the operator trusts it, name it "
                f"in EGRESS_ALLOWED_HOSTS"
            )


def validate_outbound_url_unresolved(url: str) -> None:
    """Every refusal :func:`validate_outbound_url` makes without a DNS
    lookup: a scheme other than http(s), credentials in the URL, a missing
    host, a loopback name, a literal address in a blocked range. For a URL
    stored now and fetched later (a webhook subscription's target), where
    what a name resolves to is decided at fetch time, and a lookup now
    would only be a guess (and network traffic in a write path)."""
    _outbound_host_to_resolve(url)


def validate_outbound_url(url: str) -> None:
    """Refuse outbound requests to internal / disallowed destinations.

    Validates scheme is http/https, parses the host, and (if the host
    is a literal IP or resolves to one) checks every resolved address
    against the blocked-network set. ``EGRESS_ALLOWED_HOSTS`` (env)
    short-circuits the check on exact host match. Setting
    ``DISABLE_SSRF_GUARD=1`` disables the whole guard; this is the
    documented escape hatch for tests and deployments where a network
    egress proxy already enforces the policy upstream.

    Raises :class:`SSRFGuardError` on rejection so the caller's
    ``except`` branches stay typed (the framework's outbound paths
    surface this as ``InvalidInputExternalError``).

    The hostname lookup blocks: async code awaits
    :func:`validate_outbound_url_async`, which resolves off the event loop.
    """
    target = _outbound_host_to_resolve(url)
    if target is None:
        return
    host, port = target
    # Best-effort: if resolution fails, fall through and let httpx raise.
    # Safe only because every client after this check connects through the
    # pinned backend, which resolves again and refuses what it cannot check
    # (or through the operator's proxy, which resolves for itself).
    try:
        infos = _resolve(host, port)
    except socket.gaierror:
        return
    _refuse_blocked_addresses(url, host, infos)


async def validate_outbound_url_async(url: str) -> None:
    """:func:`validate_outbound_url` for async code: the hostname lookup runs
    on the loop's resolver thread, so a slow DNS answer holds this request
    only, not every request the event loop serves."""
    target = _outbound_host_to_resolve(url)
    if target is None:
        return
    host, port = target
    try:
        infos = await _resolve_async(host, port)
    except socket.gaierror:
        return
    _refuse_blocked_addresses(url, host, infos)


# ----- Pinned connections ---------------------------------------------------
#
# A check that resolves a host and a connection that resolves it again can
# be told two different things (DNS rebinding): a name the caller controls
# answers a public address to the check and a private one to the connect.
# So the pooled clients check where they connect, at the moment they
# connect: the host is resolved once, every address is checked, and the
# socket goes only to a checked address. TLS still verifies the certificate
# against the host name (httpcore takes the name from the request's origin,
# not from the address the socket reached).


def _connect_unchecked(host: str, port: int) -> bool:
    """Whether a connection to ``host:port`` goes as it is, unchecked: the
    guard is off, or the operator trusts the host."""
    if os.environ.get(_SSRF_DEFAULT_DISABLED_ENV, "").lower() in ("1", "true", "yes"):
        return True
    names = {host.lower(), f"{host.lower()}:{port}"}
    return bool(names & set(_allowed_hosts())) or bool(names & _trusted_hosts.get())


def _checked(host: str, infos: Any) -> List[str]:
    """The addresses ``host`` resolved to, each one checked; any blocked one
    refuses them all (one name that answers both is not trusted)."""
    addresses: List[str] = []
    for info in infos:
        addr = str(info[4][0])
        if _ip_is_blocked(addr):
            raise SSRFGuardError(
                f"Refusing outbound connection: host {host!r} resolves to "
                f"blocked address {addr}; if the operator trusts it, name it "
                f"in EGRESS_ALLOWED_HOSTS"
            )
        if addr not in addresses:
            addresses.append(addr)
    if not addresses:
        raise SSRFGuardError(f"Refusing outbound connection: {host!r} has no address")
    return addresses


def _literal(host: str) -> Optional[List[str]]:
    """``[host]`` when it is an IP address (refused when blocked), else None."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    if _ip_is_blocked(host):
        raise SSRFGuardError(
            f"Refusing outbound connection: literal IP {host} in blocked network range"
        )
    return [host]


async def _resolve_async(host: str, port: int) -> Any:
    return await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )


def _resolve(host: str, port: int) -> Any:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


async def checked_addresses_async(host: str, port: int) -> Optional[List[str]]:
    """The addresses a connection to ``host:port`` may use, resolved once
    and each checked, or None when it goes unchecked (the guard is off, or
    the operator trusts the host). Raises :class:`SSRFGuardError` when the
    host resolves to a blocked address, ``socket.gaierror`` when it doesn't
    resolve. Connect only to what it returns, or the check means nothing."""
    if _connect_unchecked(host, port):
        return None
    literal = _literal(host)
    if literal is not None:
        return literal
    return _checked(host, await _resolve_async(host, port))


def checked_addresses(host: str, port: int) -> Optional[List[str]]:
    """:func:`checked_addresses_async` for sync code (the lookup blocks)."""
    if _connect_unchecked(host, port):
        return None
    literal = _literal(host)
    if literal is not None:
        return literal
    return _checked(host, _resolve(host, port))


def _to_connect(host: str, checked: Optional[List[str]]) -> List[str]:
    """Where to connect: the checked addresses, or the host itself when the
    guard leaves it unchecked (``None``). An empty check connects nowhere,
    never to the name unchecked."""
    return [host] if checked is None else list(checked)


def pinned_socket(
    host: str,
    port: int,
    timeout: Optional[float] = None,
    source_address: Optional[Tuple[str, int]] = None,
) -> socket.socket:
    """A socket connected to ``host:port`` at a checked address
    (:func:`checked_addresses`), each tried in turn: for a client that
    is not HTTP (SMTP, IMAP, Redis) and connects to an address a user may
    name. A TLS layer on it still names ``host``. Blocks: run it off the
    event loop."""
    checked = checked_addresses(host, port)
    failure: OSError = OSError(f"{host!r} resolved to no address")
    for address in _to_connect(host, checked):
        try:
            return socket.create_connection((address, port), timeout, source_address)
        except OSError as exc:
            failure = exc
    raise failure


class _CheckedAsyncBackend(httpcore.AsyncNetworkBackend):
    """httpcore's network backend, connecting only to checked addresses
    (:func:`checked_addresses_async`), each tried in turn. ``core`` is the
    httpcore module whose pool it serves: ``httpcore``, or a fork with the
    same API (``httpcore2``, under the MCP SDK's client)."""

    def __init__(self, core: Any = httpcore) -> None:
        self._core = core
        self._inner = core.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses = await checked_addresses_async(host, port)
        except socket.gaierror as exc:
            raise self._core.ConnectError(f"{host!r} does not resolve: {exc}") from exc
        failure: Exception = self._core.ConnectError(f"{host!r} resolved to no address")
        for address in _to_connect(host, addresses):
            try:
                stream: httpcore.AsyncNetworkStream = await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
                return stream
            except (self._core.ConnectError, self._core.ConnectTimeout) as exc:
                failure = exc
        raise failure

    async def connect_unix_socket(
        self, path: str, timeout: Optional[float] = None, socket_options: Any = None
    ) -> httpcore.AsyncNetworkStream:
        raise self._core.ConnectError("Refusing outbound connection to a unix socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _CheckedSyncBackend(httpcore.NetworkBackend):
    """:class:`_CheckedAsyncBackend` for the sync client."""

    def __init__(self) -> None:
        self._inner = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        try:
            addresses = checked_addresses(host, port)
        except socket.gaierror as exc:
            raise httpcore.ConnectError(f"{host!r} does not resolve: {exc}") from exc
        failure: Exception = httpcore.ConnectError(f"{host!r} resolved to no address")
        for address in _to_connect(host, addresses):
            try:
                return self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure

    def connect_unix_socket(
        self, path: str, timeout: Optional[float] = None, socket_options: Any = None
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("Refusing outbound connection to a unix socket")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def _pins(policy: "ClientPolicy") -> bool:
    """Whether ``policy``'s client connects through the checked backend.
    Not through a proxy (the operator's, or one the environment names): the
    socket then goes to the proxy, which resolves the host itself, so the
    request-time check is all the guard can do (an egress proxy that pins
    DNS enforces the rest)."""
    if policy.egress_proxy:
        return False
    proxies = getproxies()
    return not any(proxies.get(k) for k in ("http", "https", "all"))


def _pool_limits() -> Dict[str, Any]:
    limits = httpx.Limits()
    return {
        "max_connections": limits.max_connections,
        "max_keepalive_connections": limits.max_keepalive_connections,
        "keepalive_expiry": limits.keepalive_expiry,
    }


def pinned_async_transport(
    verify: Union[bool, ssl.SSLContext] = True,
) -> httpx.AsyncHTTPTransport:
    """An httpx transport whose connections go only to checked addresses
    (:func:`checked_addresses_async`): for a client built outside this
    module that reaches an address a user may name."""
    transport = httpx.AsyncHTTPTransport(verify=verify)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=httpx.create_ssl_context(verify=verify),
        network_backend=_CheckedAsyncBackend(),
        **_pool_limits(),
    )
    return transport


def pinned_async_transport2(client: Any, core: Any) -> Any:
    """:func:`pinned_async_transport` on an httpx fork and its httpcore
    (``httpx2`` and ``httpcore2``), for a library that takes an httpx2
    client (the MCP SDK, solana-py). The caller passes the two modules, as
    :func:`checked_async_backend` takes its ``core``: only the extensions
    that use the forks install them, so core never imports them."""
    transport = client.AsyncHTTPTransport()
    transport._pool = core.AsyncConnectionPool(
        ssl_context=client.create_ssl_context(),
        network_backend=checked_async_backend(core),
        **_pool_limits(),
    )
    return transport


def checked_async_backend(core: Any = httpcore) -> Any:
    """A network backend for ``core``'s connection pool that connects only
    to checked addresses: for a client built on an httpcore fork
    (``httpcore2``), whose transport this module cannot build."""
    return _CheckedAsyncBackend(core)


def pinned_sync_transport(
    verify: Union[bool, ssl.SSLContext] = True,
) -> httpx.HTTPTransport:
    """:func:`pinned_async_transport` for a sync client."""
    transport = httpx.HTTPTransport(verify=verify)
    transport._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(verify=verify),
        network_backend=_CheckedSyncBackend(),
        **_pool_limits(),
    )
    return transport


def _refused(exc: SSRFGuardError, provider: Optional[str]) -> InvalidInputExternalError:
    return InvalidInputExternalError(
        f"Outbound URL refused by SSRF guard: {exc}", provider=provider
    )


def refuse_statically(url: str) -> None:
    """The guard's checks that need no lookup (scheme, credentials in the
    URL, a blocked literal IP): what a pinned client checks before sending,
    leaving the address to :func:`checked_addresses_async` at connect."""
    _outbound_host_to_resolve(url)


# ----- Trace context --------------------------------------------------------

# W3C traceparent context var. Populated by request middleware when present.
_traceparent: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "traceparent", default=None
)


def set_traceparent(traceparent: Optional[str]) -> contextvars.Token:
    """Set the current W3C traceparent on the context. Returns the
    contextvar Token so callers can `reset()` to restore the previous value."""
    return _traceparent.set(traceparent)


def get_traceparent() -> Optional[str]:
    return _traceparent.get()


# ----- Policy ---------------------------------------------------------------


@dataclass(frozen=True)
class ClientPolicy:
    """Per-provider HTTP client policy. Used as the pool key."""

    timeout: float = 30.0
    max_retries: int = 3
    base_backoff_ms: int = 100
    max_backoff_ms: int = 5000
    jitter: float = 0.1
    tls_verify: bool = True
    # A CA bundle (PEM file) the upstream's certificate is checked against,
    # in place of the system's: a self-hosted upstream's own CA. Better than
    # turning tls_verify off.
    ca_bundle: Optional[str] = None
    egress_proxy: Optional[str] = None


def tls_verification(policy: ClientPolicy) -> Union[bool, ssl.SSLContext]:
    """What ``policy``'s clients verify certificates with: the system's CAs,
    ``ca_bundle``'s, or nothing (``tls_verify`` off)."""
    if not policy.tls_verify:
        return False
    if policy.ca_bundle:
        return ssl.create_default_context(cafile=policy.ca_bundle)
    return True


# ----- Pooled client cache --------------------------------------------------

# An ``httpx.AsyncClient`` is bound to the event loop it first sends on and
# fails on any other ("Event loop is closed"), so async clients are pooled
# per running loop; a finished loop's pool goes with it.
_shared_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[Tuple, httpx.AsyncClient]]" = (weakref.WeakKeyDictionary())
# Clients asked for outside any running loop.
_shared_unbound_clients: Dict[Tuple, httpx.AsyncClient] = {}
_shared_sync_clients: Dict[Tuple, httpx.Client] = {}


@functools.lru_cache(maxsize=1)
def _release() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("zephyrex")
    except PackageNotFoundError:
        return "unknown"


def user_agent() -> str:
    """``zephyrex/<version> (<this deployment's source>)``, sent on every
    provider request a caller does not name itself on: upstreams such as
    Wikimedia refuse anonymous clients, and an operator reading their logs
    can find who called."""
    from zephyrex.lib.Environment import env

    return f"zephyrex/{_release()} ({env('APP_REPOSITORY')})"


def _async_pool() -> Dict[Tuple, httpx.AsyncClient]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _shared_unbound_clients
    return _shared_clients.setdefault(loop, {})


def _policy_pool_key(policy: ClientPolicy) -> Tuple:
    return (
        policy.timeout,
        policy.tls_verify,
        policy.ca_bundle,
        policy.egress_proxy,
    )


async def _ssrf_request_hook_async(request: httpx.Request) -> None:
    """The destination checked as the request leaves a client that is not
    pinned (one going through a proxy): a lookup here and another at
    connect can be answered differently, so only a proxy that pins DNS
    closes that gap. A pinned client checks the address at connect
    instead (:class:`_CheckedAsyncBackend`) and runs
    :func:`_ssrf_static_hook` here."""
    await validate_outbound_url_async(str(request.url))


def _ssrf_request_hook_sync(request: httpx.Request) -> None:
    validate_outbound_url(str(request.url))


async def _ssrf_static_hook_async(request: httpx.Request) -> None:
    """A pinned client's check as the request leaves: no lookup, the
    address is checked at connect."""
    refuse_statically(str(request.url))


def _ssrf_static_hook(request: httpx.Request) -> None:
    refuse_statically(str(request.url))


def _build_async_client(policy: ClientPolicy) -> httpx.AsyncClient:
    if _pins(policy):
        return httpx.AsyncClient(
            timeout=policy.timeout,
            follow_redirects=False,
            event_hooks={"request": [_ssrf_static_hook_async]},
            transport=pinned_async_transport(tls_verification(policy)),
        )
    kwargs: Dict[str, Any] = {
        "timeout": policy.timeout,
        "verify": tls_verification(policy),
        # H-2 — disable transparent redirect-following. Each redirect
        # would need its own SSRF check; httpx's default of 20 hops is a
        # large attack surface. Providers that need redirects should
        # opt in per call by setting ``follow_redirects=True`` AND
        # ensuring the destination passes ``validate_outbound_url``.
        "follow_redirects": False,
        "event_hooks": {"request": [_ssrf_request_hook_async]},
    }
    if policy.egress_proxy:
        kwargs["proxy"] = policy.egress_proxy
    return httpx.AsyncClient(**kwargs)


def _build_sync_client(policy: ClientPolicy) -> httpx.Client:
    if _pins(policy):
        return httpx.Client(
            timeout=policy.timeout,
            follow_redirects=False,
            event_hooks={"request": [_ssrf_static_hook]},
            transport=pinned_sync_transport(tls_verification(policy)),
        )
    kwargs: Dict[str, Any] = {
        "timeout": policy.timeout,
        "verify": tls_verification(policy),
        "follow_redirects": False,
        "event_hooks": {"request": [_ssrf_request_hook_sync]},
    }
    if policy.egress_proxy:
        kwargs["proxy"] = policy.egress_proxy
    return httpx.Client(**kwargs)


def get_async_client(policy: ClientPolicy) -> httpx.AsyncClient:
    pool = _async_pool()
    key = _policy_pool_key(policy)
    client = pool.get(key)
    if client is None:
        client = _build_async_client(policy)
        pool[key] = client
    return client


def get_sync_client(policy: ClientPolicy) -> httpx.Client:
    key = _policy_pool_key(policy)
    client = _shared_sync_clients.get(key)
    if client is None:
        client = _build_sync_client(policy)
        _shared_sync_clients[key] = client
    return client


# ----- Response classification ---------------------------------------------


# How much of an error body a typed error carries.
ERROR_BODY_BYTES = 512


def _classify_response(response: httpx.Response, provider: Optional[str]) -> None:
    """Raise the appropriate `BaseExternalError` subclass for non-2xx."""
    status = response.status_code
    if 200 <= status < 300:
        return
    raise map_upstream_status(
        status,
        f"Upstream returned status {status}",
        provider=provider,
        upstream_payload=_redact_secret(_safe_response_text(response)),
        retry_after_seconds=parse_retry_after(response.headers.get("Retry-After")),
    )


def _safe_response_text(response: httpx.Response) -> str:
    """Return a bounded slice of the upstream response body.

    L-1 — the slice is small enough that an upstream error message
    cannot smuggle large internal context (PII, internal IPs, stack
    traces) through ``BaseExternalError.upstream_payload``. The
    registered-secret redactor scrubs known credentials but cannot
    catch every disclosure, so the safer default is a tighter cap.
    """
    try:
        return response.text[:ERROR_BODY_BYTES]
    except Exception:
        return "<unreadable response body>"


def _maybe_parse_model(
    response: httpx.Response, model: Optional[Type[BaseModel]]
) -> Any:
    if model is None:
        try:
            return response.json()
        except Exception:
            return response.text
    return model.model_validate(response.json())


async def _send(
    client: httpx.AsyncClient,
    provider: Optional[str],
    max_bytes: Optional[int],
    method: str,
    url: str,
    *,
    timeout: float,
    **sending: Any,
) -> httpx.Response:
    """One request's response, read whole; past ``max_bytes`` a refusal's body
    is cut there and any other answer raises ``PermanentExternalError``. A
    capped answer is asked for uncompressed, and refused otherwise: a small
    one could unpack into a great deal."""
    if max_bytes is None:
        return await client.request(method, url, timeout=timeout, **sending)
    body = bytearray()
    sending["headers"] = {**sending["headers"], "Accept-Encoding": "identity"}
    async with asyncio.timeout(timeout):
        async with client.stream(method, url, timeout=timeout, **sending) as answer:
            packing = answer.headers.get("content-encoding", "identity")
            packed = packing.strip().lower() != "identity"
            if packed and answer.is_success:
                raise PermanentExternalError(
                    f"The answer of {_where(url)} came compressed ({packing[:20]})",
                    provider=provider,
                )
            async for chunk in answer.aiter_bytes():
                if packed:  # a refusal: its status says enough
                    break
                body.extend(chunk)
                if len(body) <= max_bytes:
                    continue
                if answer.is_success:
                    raise PermanentExternalError(
                        f"The answer of {_where(url)} is over the {max_bytes} "
                        "bytes allowed",
                        provider=provider,
                    )
                del body[max_bytes:]
                break
    # The body is complete: what described its transfer is gone.
    kept = [
        (name, value)
        for name, value in answer.headers.multi_items()
        if name.lower()
        not in ("content-encoding", "content-length", "transfer-encoding")
    ]
    return httpx.Response(
        answer.status_code, headers=kept, content=bytes(body), request=answer.request
    )


# ----- Client ---------------------------------------------------------------


# Item 33 — set of provider classes for which the framework has already
# emitted the "version-without-header" warning. Keyed on the bound provider
# class so the warning fires exactly once per (provider, version) pair.
_versioning_warned: set = set()


def _maybe_warn_version_without_header(provider: Any) -> None:
    """Emit a one-shot warning when a bound provider declares
    `external_api_version` but no `external_api_version_header`.

    The version is then assumed to be consumed by the SDK (e.g. Stripe's
    Python SDK reads `stripe.api_version`) rather than as a wire header.
    """
    if provider is None:
        return
    version = getattr(provider, "external_api_version", None)
    header = getattr(provider, "external_api_version_header", None)
    if not version or header:
        return
    key = (provider, version)
    if key in _versioning_warned:
        return
    _versioning_warned.add(key)
    name = getattr(provider, "__name__", provider.__class__.__name__)
    logging.getLogger("ProviderHTTP").warning(
        "Provider %s declares external_api_version=%r without "
        "external_api_version_header; the version will not be injected "
        "as an outbound header (SDK-consumed only).",
        name,
        version,
    )


DEFAULT_MAX_REDIRECTS = 5


@dataclass(frozen=True)
class FetchedResource:
    """A body read by ``ProviderHTTPClient.fetch``: where it was finally
    found (after redirects), its status and content type, and its bytes,
    ``truncated`` when the cap cut it short."""

    url: str
    status: int
    content_type: str
    body: bytes
    truncated: bool


class ProviderHTTPClient:
    """Async HTTP client wrapping `httpx.AsyncClient` with the provider
    cross-cutting pipeline.

    Construct one per provider instance. The underlying `httpx.AsyncClient`
    is pooled across all `ProviderHTTPClient` instances that share the same
    `ClientPolicy` (modulo the proxy/TLS keys).

    `provider` is the bound provider class (subclass of
    `AbstractStaticProvider`). When supplied, the client reads cross-cutting
    ClassVars off it — currently `external_api_version` and
    `external_api_version_header` (Item 33) for header injection.
    """

    def __init__(
        self,
        policy: Optional[ClientPolicy] = None,
        auth_strategy: Optional[AuthStrategy] = None,
        rate_limit: Optional[TokenBucket] = None,
        provider_name: Optional[str] = None,
        provider: Optional[Any] = None,
    ) -> None:
        self.policy = policy or ClientPolicy()
        self.auth_strategy = auth_strategy
        self.rate_limit = rate_limit
        self.provider_name = provider_name
        self.provider = provider
        self._logger = logging.getLogger(f"ProviderHTTP.{provider_name or 'default'}")
        _maybe_warn_version_without_header(provider)

    # --- Pipeline helpers ---

    def _build_headers(
        self,
        extra_headers: Optional[Mapping[str, str]],
        idempotency_key: Optional[str],
        requester_id: Optional[str],
    ) -> Dict[str, str]:
        headers: Dict[str, str] = {"User-Agent": user_agent()}
        tp = get_traceparent()
        if tp:
            headers["traceparent"] = tp
        if self.auth_strategy is not None:
            self.auth_strategy.refresh_if_needed()
            headers.update(self.auth_strategy.headers_for(requester_id))
        # Item 33 — upstream API version pinning. Same pipeline step as
        # auth strategy header injection: when the bound provider declares
        # both a version and a header name, inject as a wire header.
        if self.provider is not None:
            version = getattr(self.provider, "external_api_version", None)
            header_name = getattr(self.provider, "external_api_version_header", None)
            if version and header_name:
                headers[header_name] = version
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _build_params(
        self, extra_params: Optional[Mapping[str, Any]], requester_id: Optional[str]
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if self.auth_strategy is not None:
            params.update(self.auth_strategy.params_for(requester_id))
        if extra_params:
            params.update(extra_params)
        return params

    def _maybe_modify_body(self, body: Any, requester_id: Optional[str]) -> Any:
        if self.auth_strategy is None or body is None:
            return body
        return self.auth_strategy.body_modifier(requester_id, body)

    def _acquire_rate_token(self, deadline_ms: Optional[int]) -> None:
        if self.rate_limit is None:
            return
        timeout = (deadline_ms / 1000.0) if deadline_ms else None
        if not self.rate_limit.acquire_blocking(timeout=timeout):
            raise RateLimitExternalError(
                "Local rate-limit acquire timeout",
                provider=self.provider_name,
            )

    def _resolve_timeout(self, deadline_ms: Optional[int]) -> float:
        # Item 47 — when no per-call deadline_ms is supplied, fall back to
        # the inbound request's remaining budget so cross-layer budgets
        # cooperate instead of stacking. A `DeadlineExceededError` raised
        # by the per-call check propagates up to the inbound middleware,
        # which surfaces it as 504.
        if deadline_ms is None:
            try:
                from zephyrex.lib.RequestContext import (
                    DeadlineExceededError,
                    remaining_deadline_ms,
                )

                request_remaining = remaining_deadline_ms()
                if request_remaining is not None:
                    if request_remaining <= 0:
                        raise DeadlineExceededError(elapsed_ms=0, layer="provider_http")
                    deadline_ms = request_remaining
            except ImportError:  # pragma: no cover - test isolation
                pass
        if deadline_ms is not None:
            return max(0.001, deadline_ms / 1000.0)
        return self.policy.timeout

    # --- Public verb methods (async) ---

    async def _check_before_send(self, url: str) -> None:
        """The guard's check before a request spends a pool slot, its time
        budget or its auth headers: without a lookup for a pinned client
        (its connect checks the address), with one otherwise."""
        try:
            if _pins(self.policy):
                refuse_statically(url)
            else:
                await validate_outbound_url_async(url)
        except SSRFGuardError as exc:
            raise _refused(exc, self.provider_name) from exc

    async def fetch(
        self,
        url: str,
        *,
        max_bytes: int,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        headers: Optional[Mapping[str, str]] = None,
    ) -> FetchedResource:
        """GET ``url`` for its body, read no further than ``max_bytes``
        (the rest is dropped and ``truncated`` set), following up to
        ``max_redirects`` redirects, each of them checked by the SSRF
        guard as the first address was: a public page cannot redirect
        the server into its own network."""
        current = url
        merged_headers = self._build_headers(headers, None, None)
        client = get_async_client(self.policy)
        for _ in range(max_redirects + 1):
            await self._check_before_send(current)
            self._acquire_rate_token(None)
            try:
                async with client.stream(
                    "GET",
                    current,
                    headers=merged_headers,
                    timeout=self._resolve_timeout(None),
                ) as response:
                    if response.is_redirect and response.headers.get("location"):
                        current = urljoin(current, response.headers["location"])
                        continue
                    body = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            del body[max_bytes:]
                            truncated = True
                            break
            except SSRFGuardError as exc:
                raise _refused(exc, self.provider_name) from exc
            except httpx.TimeoutException as exc:
                raise TransientExternalError(
                    f"Timeout fetching {_where(current)}",
                    provider=self.provider_name,
                    cause=exc,
                )
            except httpx.RequestError as exc:
                raise TransientExternalError(
                    f"Network error fetching {_where(current)}: {exc!s}",
                    provider=self.provider_name,
                    cause=exc,
                )
            if not 200 <= response.status_code < 300:
                raise map_upstream_status(
                    response.status_code,
                    f"Upstream returned status {response.status_code}",
                    provider=self.provider_name,
                    upstream_payload=_redact_secret(
                        bytes(body[:ERROR_BODY_BYTES]).decode("utf-8", "replace")
                    ),
                    retry_after_seconds=parse_retry_after(
                        response.headers.get("Retry-After")
                    ),
                )
            return FetchedResource(
                url=current,
                status=response.status_code,
                content_type=response.headers.get("content-type", ""),
                body=bytes(body),
                truncated=truncated,
            )
        raise InvalidInputExternalError(
            f"{_where(url)} redirected more than {max_redirects} times",
            provider=self.provider_name,
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        model: Optional[Type[BaseModel]] = None,
        raw: bool = False,
        idempotency_key: Optional[str] = None,
        deadline_ms: Optional[int] = None,
        requester_id: Optional[str] = None,
        json: Any = None,
        data: Any = None,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        max_bytes: Optional[int] = None,
        **kwargs: Any,
    ) -> Any:
        """The answer to one call: its JSON (else its text), ``model`` read
        from it, or the response itself (``raw``). With ``max_bytes`` a longer
        answer raises ``PermanentExternalError`` without being read to its
        end, and the timeout covers the whole answer, not each wait for data:
        for an address the server's operator did not choose."""
        # H-2 — refuse outbound to internal/loopback/link-local before we
        # spend pool slots, time budget, or auth headers on the request.
        await self._check_before_send(url)
        merged_headers = self._build_headers(headers, idempotency_key, requester_id)
        merged_params = self._build_params(params, requester_id)
        modified_json = self._maybe_modify_body(json, requester_id)
        modified_data = (
            self._maybe_modify_body(data, requester_id) if json is None else data
        )
        self._acquire_rate_token(deadline_ms)
        client = get_async_client(self.policy)
        try:
            response = await _send(
                client,
                self.provider_name,
                max_bytes,
                method,
                url,
                headers=merged_headers,
                params=merged_params or None,
                json=modified_json,
                data=modified_data,
                timeout=self._resolve_timeout(deadline_ms),
                **kwargs,
            )
        except SSRFGuardError as exc:
            raise _refused(exc, self.provider_name) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise TransientExternalError(
                f"Timeout calling {method} {_where(url)}",
                provider=self.provider_name,
                cause=exc,
            )
        except httpx.RequestError as exc:
            raise TransientExternalError(
                f"Network error calling {method} {_where(url)}: {exc!s}",
                provider=self.provider_name,
                cause=exc,
            )
        _classify_response(response, self.provider_name)
        # raw: the response itself, for a binary body decoding would corrupt.
        return response if raw else _maybe_parse_model(response, model)

    async def stream_lines(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        headers: Optional[Mapping[str, str]] = None,
        requester_id: Optional[str] = None,
        deadline_ms: Optional[int] = None,
    ) -> AsyncIterator[str]:
        """The response body's lines as they arrive (server-sent events, JSON
        lines), with :meth:`request`'s SSRF guard, rate limit, headers and
        typed errors: a non-2xx answer raises before any line, as
        :meth:`request` would; the connection failing or stalling past the
        read timeout mid-stream raises ``TransientExternalError`` there. The
        timeout applies to each wait for data, not to the whole stream."""
        await self._check_before_send(url)
        merged_headers = self._build_headers(headers, None, requester_id)
        body = self._maybe_modify_body(json, requester_id)
        self._acquire_rate_token(deadline_ms)
        client = get_async_client(self.policy)
        try:
            async with client.stream(
                method,
                url,
                headers=merged_headers,
                json=body,
                timeout=self._resolve_timeout(deadline_ms),
            ) as response:
                if not 200 <= response.status_code < 300:
                    raw = await response.aread()
                    raise map_upstream_status(
                        response.status_code,
                        f"Upstream returned status {response.status_code}",
                        provider=self.provider_name,
                        upstream_payload=_redact_secret(
                            raw[:ERROR_BODY_BYTES].decode("utf-8", "replace")
                        ),
                        retry_after_seconds=parse_retry_after(
                            response.headers.get("Retry-After")
                        ),
                    )
                async for line in response.aiter_lines():
                    yield line
        except SSRFGuardError as exc:
            raise _refused(exc, self.provider_name) from exc
        except httpx.TimeoutException as exc:
            raise TransientExternalError(
                f"Timeout streaming {method} {_where(url)}",
                provider=self.provider_name,
                cause=exc,
            )
        except httpx.RequestError as exc:
            raise TransientExternalError(
                f"Network error streaming {method} {_where(url)}: {exc!s}",
                provider=self.provider_name,
                cause=exc,
            )

    async def get(self, url: str, **kw: Any) -> Any:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw: Any) -> Any:
        return await self.request("POST", url, **kw)

    async def put(self, url: str, **kw: Any) -> Any:
        return await self.request("PUT", url, **kw)

    async def patch(self, url: str, **kw: Any) -> Any:
        return await self.request("PATCH", url, **kw)

    async def delete(self, url: str, **kw: Any) -> Any:
        return await self.request("DELETE", url, **kw)


class ProviderHTTPClientSync:
    """Synchronous variant of `ProviderHTTPClient` wrapping `httpx.Client`."""

    def __init__(
        self,
        policy: Optional[ClientPolicy] = None,
        auth_strategy: Optional[AuthStrategy] = None,
        rate_limit: Optional[TokenBucket] = None,
        provider_name: Optional[str] = None,
        provider: Optional[Any] = None,
    ) -> None:
        self.policy = policy or ClientPolicy()
        self.auth_strategy = auth_strategy
        self.rate_limit = rate_limit
        self.provider_name = provider_name
        self.provider = provider
        self._logger = logging.getLogger(f"ProviderHTTP.{provider_name or 'default'}")
        self._async_helper = ProviderHTTPClient(
            policy=policy,
            auth_strategy=auth_strategy,
            rate_limit=rate_limit,
            provider_name=provider_name,
            provider=provider,
        )

    def _build_headers(self, *a: Any, **k: Any) -> Dict[str, str]:
        return self._async_helper._build_headers(*a, **k)

    def _build_params(self, *a: Any, **k: Any) -> Dict[str, Any]:
        return self._async_helper._build_params(*a, **k)

    def _maybe_modify_body(self, *a: Any, **k: Any) -> Any:
        return self._async_helper._maybe_modify_body(*a, **k)

    def _acquire_rate_token(self, deadline_ms: Optional[int]) -> None:
        self._async_helper._acquire_rate_token(deadline_ms)

    def _resolve_timeout(self, deadline_ms: Optional[int]) -> float:
        return self._async_helper._resolve_timeout(deadline_ms)

    def request(
        self,
        method: str,
        url: str,
        *,
        model: Optional[Type[BaseModel]] = None,
        raw: bool = False,
        idempotency_key: Optional[str] = None,
        deadline_ms: Optional[int] = None,
        requester_id: Optional[str] = None,
        json: Any = None,
        data: Any = None,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> Any:
        # H-2 — see ProviderHTTPClient.request for rationale.
        try:
            if _pins(self.policy):
                refuse_statically(url)
            else:
                validate_outbound_url(url)
        except SSRFGuardError as exc:
            raise _refused(exc, self.provider_name) from exc
        merged_headers = self._build_headers(headers, idempotency_key, requester_id)
        merged_params = self._build_params(params, requester_id)
        modified_json = self._maybe_modify_body(json, requester_id)
        modified_data = (
            self._maybe_modify_body(data, requester_id) if json is None else data
        )
        self._acquire_rate_token(deadline_ms)
        client = get_sync_client(self.policy)
        try:
            response = client.request(
                method,
                url,
                headers=merged_headers,
                params=merged_params or None,
                json=modified_json,
                data=modified_data,
                timeout=self._resolve_timeout(deadline_ms),
                **kwargs,
            )
        except SSRFGuardError as exc:
            raise _refused(exc, self.provider_name) from exc
        except httpx.TimeoutException as exc:
            raise TransientExternalError(
                f"Timeout calling {method} {_where(url)}",
                provider=self.provider_name,
                cause=exc,
            )
        except httpx.RequestError as exc:
            raise TransientExternalError(
                f"Network error calling {method} {_where(url)}: {exc!s}",
                provider=self.provider_name,
                cause=exc,
            )
        _classify_response(response, self.provider_name)
        # raw: the response itself, for a binary body decoding would corrupt.
        return response if raw else _maybe_parse_model(response, model)

    def get(self, url: str, **kw: Any) -> Any:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> Any:
        return self.request("POST", url, **kw)

    def put(self, url: str, **kw: Any) -> Any:
        return self.request("PUT", url, **kw)

    def patch(self, url: str, **kw: Any) -> Any:
        return self.request("PATCH", url, **kw)

    def delete(self, url: str, **kw: Any) -> Any:
        return self.request("DELETE", url, **kw)


__all__ = [
    "ClientPolicy",
    "ProviderHTTPClient",
    "ProviderHTTPClientSync",
    "set_traceparent",
    "get_traceparent",
    "get_async_client",
    "get_sync_client",
    "validate_outbound_url",
    "validate_outbound_url_unresolved",
    "checked_addresses",
    "checked_addresses_async",
    "checked_async_backend",
    "pinned_async_transport",
    "pinned_socket",
    "pinned_sync_transport",
    "refuse_statically",
    "validate_outbound_url_async",
    "trusted_hosts",
    "SSRFGuardError",
]

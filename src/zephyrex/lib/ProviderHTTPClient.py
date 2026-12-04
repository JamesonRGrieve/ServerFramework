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
)
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel

from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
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
    """The scheme and host of ``url``: what a failure message may name. A
    path or query can carry a secret (a Telegram bot token is a path
    segment, API keys travel as parameters)."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "<url>"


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
        _trusted_hosts.reset(token)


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
            f"Refusing outbound URL {url!r}: scheme {scheme!r} not in {{http, https}}"
        )
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise SSRFGuardError(
            f"Refusing outbound URL {url!r}: embedded credentials / userinfo not allowed"
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise SSRFGuardError(f"Refusing outbound URL {url!r}: missing host")
    port = parsed.port
    allow_key_with_port = f"{host}:{port}" if port else host
    allow = _allowed_hosts()
    if host in allow or allow_key_with_port in allow:
        return None
    trusted = _trusted_hosts.get()
    if host in trusted or allow_key_with_port in trusted:
        return None

    # Literal-IP fast path.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host, port or 80
    if _ip_is_blocked(host):
        raise SSRFGuardError(
            f"Refusing outbound URL {url!r}: literal IP {host} in "
            "blocked network range"
        )
    return None


def _refuse_blocked_addresses(url: str, host: str, infos: Any) -> None:
    for info in infos:
        addr = info[4][0]
        if _ip_is_blocked(addr):
            raise SSRFGuardError(
                f"Refusing outbound URL {url!r}: host {host!r} resolves to "
                f"blocked address {addr}; if the operator trusts it, name it "
                f"in EGRESS_ALLOWED_HOSTS"
            )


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
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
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
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except socket.gaierror:
        return
    _refuse_blocked_addresses(url, host, infos)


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
    egress_proxy: Optional[str] = None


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
        policy.egress_proxy,
    )


async def _ssrf_request_hook_async(request: httpx.Request) -> None:
    """M-2 — re-validate the destination at the moment the request leaves
    the client. The earlier call in :meth:`ProviderHTTPClient.request`
    catches the typical case; this second call shrinks the
    DNS-rebinding TOCTOU window between the policy check and the actual
    socket connect, since both ``getaddrinfo`` calls happen within a
    few microseconds and against the same in-process resolver cache.
    Note: a determined DNS-rebinding attacker can still race httpx's
    own connection-time resolution, but the comprehensive blocked-network
    list rejects every private-range result, so the rebound IP must
    target a public address to evade. Operators in regulated
    deployments should enforce egress through a proxy that pins DNS.
    """
    await validate_outbound_url_async(str(request.url))


def _ssrf_request_hook_sync(request: httpx.Request) -> None:
    validate_outbound_url(str(request.url))


def _build_async_client(policy: ClientPolicy) -> httpx.AsyncClient:
    kwargs: Dict[str, Any] = {
        "timeout": policy.timeout,
        "verify": policy.tls_verify,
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
    kwargs: Dict[str, Any] = {
        "timeout": policy.timeout,
        "verify": policy.tls_verify,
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
            try:
                await validate_outbound_url_async(current)
            except SSRFGuardError as exc:
                raise InvalidInputExternalError(
                    f"Outbound URL refused by SSRF guard: {exc}",
                    provider=self.provider_name,
                )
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
        **kwargs: Any,
    ) -> Any:
        # H-2 — refuse outbound to internal/loopback/link-local before we
        # spend pool slots, time budget, or auth headers on the request.
        try:
            await validate_outbound_url_async(url)
        except SSRFGuardError as exc:
            raise InvalidInputExternalError(
                f"Outbound URL refused by SSRF guard: {exc}",
                provider=self.provider_name,
            )
        merged_headers = self._build_headers(headers, idempotency_key, requester_id)
        merged_params = self._build_params(params, requester_id)
        modified_json = self._maybe_modify_body(json, requester_id)
        modified_data = (
            self._maybe_modify_body(data, requester_id) if json is None else data
        )
        self._acquire_rate_token(deadline_ms)
        client = get_async_client(self.policy)
        try:
            response = await client.request(
                method,
                url,
                headers=merged_headers,
                params=merged_params or None,
                json=modified_json,
                data=modified_data,
                timeout=self._resolve_timeout(deadline_ms),
                **kwargs,
            )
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
        try:
            await validate_outbound_url_async(url)
        except SSRFGuardError as exc:
            raise InvalidInputExternalError(
                f"Outbound URL refused by SSRF guard: {exc}",
                provider=self.provider_name,
            )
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
                    )
                async for line in response.aiter_lines():
                    yield line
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
            validate_outbound_url(url)
        except SSRFGuardError as exc:
            raise InvalidInputExternalError(
                f"Outbound URL refused by SSRF guard: {exc}",
                provider=self.provider_name,
            )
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
    "validate_outbound_url_async",
    "trusted_hosts",
    "SSRFGuardError",
]

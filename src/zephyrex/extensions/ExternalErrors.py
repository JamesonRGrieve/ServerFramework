# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Typed external error hierarchy and rotation policy primitives.

These types are the canonical contract between the Provider Rotation system
(`RotationManager`, `AbstractStaticProvider`) and the rest of the framework
(`AbstractExternalManager`, `AbstractBLLManager`, FastAPI/Strawberry layers).

A `*_via_provider` method returns the raw payload on success and raises
one of the `BaseExternalError` subclasses on failure. The rotation system reads
`error.failure_class` (implicit from the type) to decide whether to retry,
back off, mark the provider unhealthy, or surface the error directly to the
caller.

Item 1 — Unified result contract / typed external errors.
Item 2 — RotationPolicy dataclass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, ClassVar, Literal, Optional

from pydantic import BaseModel


class BaseExternalError(Exception):
    """
    Base class for all caller-facing external provider errors.

    Subclasses correspond to the four failure classes the rotation system
    distinguishes. Each subclass carries a class-level `runbook_url` that
    operators can follow when investigating a production incident.

    Attributes:
        message: Human-readable detail of the error.
        provider: Name of the provider that produced the error, when known.
        ability: Name of the ability or operation that was being performed.
        upstream_status: Numeric status code returned by the upstream, if any.
        upstream_payload: Raw payload returned by the upstream, if any.
        runbook_url: Class-level pointer to the operator runbook entry.
    """

    runbook_url: ClassVar[Optional[str]] = None

    def __init__(
        self,
        message: str = "",
        *,
        provider: Optional[str] = None,
        ability: Optional[str] = None,
        upstream_status: Optional[int] = None,
        upstream_payload: Any = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.ability = ability
        self.upstream_status = upstream_status
        self.upstream_payload = upstream_payload
        self.cause = cause

    def __str__(self) -> str:
        parts = [self.message or self.__class__.__name__]
        if self.provider:
            parts.append(f"provider={self.provider}")
        if self.ability:
            parts.append(f"ability={self.ability}")
        if self.upstream_status is not None:
            parts.append(f"status={self.upstream_status}")
        return " | ".join(parts)


class TransientExternalError(BaseExternalError):
    """5xx-shaped failures. Retried per the provider's backoff policy; on
    exhaustion advances to the next provider in the chain."""

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/transient-external-error"
    )


class AuthExternalError(BaseExternalError):
    """401 / 403 with auth-failure semantics. Marks the provider unhealthy
    for a cool-down window and advances without consuming retry budget."""

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/auth-external-error"
    )


class NotConfiguredExternalError(AuthExternalError):
    """The provider instance lacks a setting no call can go without (an API
    key, an account id). Like any refused credential it is skipped at once
    for the next account in the chain, without retries: retrying an
    account that can never succeed only delays the one that can."""

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/auth-external-error"
    )


class InvalidInputExternalError(BaseExternalError):
    """4xx-shaped request defects (validation, missing required fields,
    operator-detected bad arguments). Never triggers rotation."""

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/invalid-input-external-error"
    )


class RateLimitExternalError(BaseExternalError):
    """429-shaped failures. Honors `Retry-After` (or per-provider parser
    equivalent) and backs off against the same provider with exponential
    delay and jitter; does not advance the chain.

    Carries an optional `retry_after_seconds` indicating how long the caller
    or rotation system should wait before retrying.
    """

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/rate-limit-external-error"
    )

    def __init__(
        self,
        message: str = "",
        *,
        retry_after_seconds: Optional[float] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.retry_after_seconds = retry_after_seconds


class PermanentExternalError(BaseExternalError):
    """An upstream response indicating the operation will never succeed
    against any provider in this chain (e.g., resource permanently
    deleted, account permanently suspended). Never retried."""

    runbook_url: ClassVar[Optional[str]] = (
        "https://docs.zephyrex.dev/runbooks/permanent-external-error"
    )


# Specialized errors for narrower failure modes -------------------------------


class InvalidPaginationError(InvalidInputExternalError):
    """Raised when a pagination `next_token` is malformed or the embedded
    `query_hash` does not match the new query parameters."""


class UnsupportedOperatorError(InvalidInputExternalError):
    """Raised by a query DSL translator when it is asked to translate an
    operator the upstream does not support."""


class NavigationNotIncludedError(InvalidInputExternalError):
    """Raised when an external navigation property is accessed without
    being named in the request's `include` set, while strict mode is on."""


def unexpected_failure(
    exc: BaseException,
    what: str,
    *,
    provider: Optional[str] = None,
    ability: Optional[str] = None,
) -> "TransientExternalError":
    """The typed error for an exception no mapper recognised (a library's or
    the network's): transient, since it may succeed on a retry or the next
    provider, and retries are bounded (so is a bug that always raises).
    Only a typed 4xx or a validation failure is permanent. The message
    names ``what`` failed and the exception's kind, never its text, which
    can carry the request, the account's data or a credential."""
    return TransientExternalError(
        f"{what}: {type(exc).__name__}",
        provider=provider,
        ability=ability,
        cause=exc,
    )


def map_upstream_status(
    status: int,
    message: str = "",
    *,
    provider: Optional[str] = None,
    upstream_payload: Any = None,
    retry_after_seconds: Optional[float] = None,
) -> BaseExternalError:
    """The typed error for a non-2xx upstream status.

    429 -> RateLimit, 401/403 -> Auth, other 4xx -> InvalidInput,
    5xx -> Transient, anything else -> Permanent.
    """
    if status == 429:
        return RateLimitExternalError(
            message,
            retry_after_seconds=retry_after_seconds,
            provider=provider,
            upstream_status=status,
            upstream_payload=upstream_payload,
        )
    error_class: type[BaseExternalError]
    if status in (401, 403):
        error_class = AuthExternalError
    elif 400 <= status < 500:
        error_class = InvalidInputExternalError
    elif 500 <= status < 600:
        error_class = TransientExternalError
    else:
        error_class = PermanentExternalError
    return error_class(
        message,
        provider=provider,
        upstream_status=status,
        upstream_payload=upstream_payload,
    )


# RotationPolicy --------------------------------------------------------------


@dataclass
class RotationPolicy:
    """
    Per-provider rotation policy describing how each failure class is
    handled by the rotation system.

    Dispatch behavior (consumed by `RotationManager`, owned by Batch B):

    - `TransientExternalError`: retry up to `transient_max_retries` times
      against the same provider with exponential backoff between
      `transient_base_ms` and `transient_max_ms` (multiplied by a random
      `transient_jitter` factor in `[1 - jitter, 1 + jitter]`). On
      exhaustion, advance to the next provider in the chain.
    - `RateLimitExternalError`: honor `error.retry_after_seconds` if
      present, else fall back to exponential backoff between
      `rate_limit_base_ms` and `rate_limit_max_ms`. Stay on the same
      provider for up to `rate_limit_max_retries` waits, then advance (a
      provider that answers 429 forever must not hold its caller forever).
    - `AuthExternalError`: mark the provider unhealthy for
      `auth_cooldown_seconds`, advance to the next provider, do not
      consume the retry budget.
    - `InvalidInputExternalError` / `PermanentExternalError`: surface
      directly to the caller; do not retry; do not advance.

    `header_parser` is an optional callable that extracts a structured
    rate-limit signal (`retry_after_seconds`, `quota_remaining`, etc.)
    from the upstream response headers when the upstream uses a
    non-standard header shape.
    """

    transient_max_retries: int = 3
    transient_base_ms: int = 100
    transient_max_ms: int = 5000
    transient_jitter: float = 0.1
    rate_limit_base_ms: int = 1000
    rate_limit_max_ms: int = 60000
    rate_limit_max_retries: int = 5
    auth_cooldown_seconds: int = 300
    header_parser: Optional[Callable[[Any], dict]] = field(default=None, repr=False)


def default_rotation_policy() -> RotationPolicy:
    """Return a `RotationPolicy` populated with the framework defaults.

    Provider authors that want the standard behavior can simply omit
    `rotation_policy = ...` on their class; the framework's RotationManager
    will fall back to this factory.
    """

    return RotationPolicy()


# ---- Item 48: Graceful degradation contract ----------------------------------


class DegradationMode(str, Enum):
    """Item 48 — three degradation modes that determine what the framework
    does when a non-critical provider exhausts its rotation chain.

    Values are string-typed so they round-trip cleanly through OpenAPI /
    audit logs / GraphQL introspection without a custom serializer.
    """

    FAIL_FAST = "fail_fast"
    """Default. Raise ``HTTPException(500)`` on rotation exhaustion. The
    operation surface is synchronous and the caller learns of failure
    immediately. Correct for transactional operations whose downstream
    behavior depends on the upstream's success (e.g. billing capture)."""

    QUEUE_AND_RETRY = "queue_and_retry"
    """Outbox-mediated. On rotation exhaustion the operation enrolls in
    the outbox (Item 35); the route returns ``202 Accepted`` with a
    tracking id; the outbox drain service performs the operation in the
    background; the client polls the tracking id (or subscribes via a
    webhook from Item 5) for completion. The SLA shifts from synchronous
    to asynchronous; clients calling such operations must know to handle
    202 responses. Correct for non-blocking sends like marketing email
    where eventual delivery is acceptable."""

    SILENT_DROP = "silent_drop"
    """Log and return success on rotation exhaustion. **Dangerous.** Only
    valid for genuinely fire-and-forget operations like analytics
    beacons. The framework emits a mandatory metric
    ``provider_silent_drop_total{provider, ability}`` on every
    silent-drop occurrence so operators can dashboard the rate; a
    non-zero rate on an operation that was not deliberately marked
    silent-drop is the alert signal for misconfiguration."""


@dataclass(frozen=True)
class DegradationPolicy:
    """Item 48 — per-ability degradation declaration consumed by the
    rotation system on chain exhaustion.

    Fields:
        mode: which of the three modes above applies.
        outbox_retention_days: how long the queue-and-retry outbox
            retains entries before considering them permanently failed
            (defaults to 7). Ignored unless ``mode == QUEUE_AND_RETRY``.
        outbox_max_attempts: maximum number of outbox-driven retries
            before the entry moves to the dead-letter queue (Item 35).
            Defaults to 5.

    The choice between modes is part of the API contract: switching an
    operation between ``FAIL_FAST`` and ``QUEUE_AND_RETRY`` is a breaking
    change because the response shape (200 vs 202) and the SLA
    (synchronous vs eventual) shift. Treat mode changes as version bumps
    per Item 39.
    """

    mode: DegradationMode = DegradationMode.FAIL_FAST
    outbox_retention_days: int = 7
    outbox_max_attempts: int = 5


def fail_fast() -> DegradationPolicy:
    """Convenience constructor for the default `FAIL_FAST` policy."""
    return DegradationPolicy(mode=DegradationMode.FAIL_FAST)


def queue_and_retry(
    *, outbox_retention_days: int = 7, outbox_max_attempts: int = 5
) -> DegradationPolicy:
    """Convenience constructor for `QUEUE_AND_RETRY` with explicit
    retention / attempt knobs."""
    return DegradationPolicy(
        mode=DegradationMode.QUEUE_AND_RETRY,
        outbox_retention_days=outbox_retention_days,
        outbox_max_attempts=outbox_max_attempts,
    )


def silent_drop() -> DegradationPolicy:
    """Convenience constructor for the dangerous `SILENT_DROP` policy.

    Authors using this must accept that successful return values will be
    emitted on actual upstream failure; the framework requires a
    deliberate opt-in via this constructor (rather than a bare
    ``DegradationPolicy(mode=SILENT_DROP)``) to make grep-ability
    explicit during code review.
    """
    return DegradationPolicy(mode=DegradationMode.SILENT_DROP)


def default_degradation_policy() -> DegradationPolicy:
    """Item 48 — the framework default is always `FAIL_FAST`.

    Provider authors that omit ``degradation_policy`` on their abilities
    inherit this default. Opting into the riskier modes requires an
    explicit declaration so degradation is visible in code review.
    """
    return DegradationPolicy()


@dataclass(frozen=True)
class QueuedForRetry:
    """Item 48 — sentinel returned by `RotationManager.rotate` when the
    active provider's `DegradationPolicy` is `QUEUE_AND_RETRY` and the
    rotation chain has been exhausted.

    Carries the outbox `tracking_id` so HTTP routes can render
    ``{"status": "accepted", "tracking_id": ...}`` with status 202.
    Callers that care about 202 semantics check
    ``isinstance(result, QueuedForRetry)``.
    """

    tracking_id: str
    status: str = "accepted"


@dataclass(frozen=True)
class SilentDropped:
    """Item 48 — sentinel returned by `RotationManager.rotate` when the
    active provider's `DegradationPolicy` is `SILENT_DROP` and the
    rotation chain has been exhausted. The framework logs and emits the
    `provider_silent_drop_total` metric before returning this sentinel.
    """

    provider: Optional[str] = None
    ability: Optional[str] = None


# Item 48 — shared degradation-sentinel projection (single source of truth).
#
# The knowledge of *which* rotation degradation sentinels exist and *what
# fields* each one projects onto the wire lives here, once. The FastAPI and
# Strawberry emitters both call `extract_degradation_sentinel` and render the
# returned `NormalizedSentinel` into their own transport, rather than
# re-encoding the sentinel field set independently (which had already drifted:
# one emitter hard-coded the queued status while the other read the sentinel's
# real attribute).

SILENT_DROPPED_STATUS: Literal["silent_dropped"] = "silent_dropped"
"""Wire-level status discriminator for a SILENT_DROP projection.

The `SilentDropped` sentinel carries no status attribute of its own; this is
the shared constant both transports advertise for it, mirrored by
`SilentDroppedModel.status` and the GraphQL `SilentDroppedGQL.status`.
"""


@dataclass(frozen=True)
class NormalizedSentinel:
    """Item 48 — transport-agnostic projection of a rotation degradation
    sentinel, produced by :func:`extract_degradation_sentinel`.

    ``kind`` discriminates the two sentinel families and fixes which fields
    are populated:

    - ``"queued"`` (from :class:`QueuedForRetry`): ``status`` and
      ``tracking_id`` (the outbox handle) are populated; ``provider`` /
      ``ability`` are ``None``.
    - ``"silent_dropped"`` (from :class:`SilentDropped`): ``status`` and the
      ``(provider, ability)`` pair are populated; ``tracking_id`` is ``None``.

    Emitters map this onto their transport: FastAPI selects the HTTP status
    code (202 vs 200) and builds the JSON body from these fields; Strawberry
    builds the matching typed GraphQL object.
    """

    kind: Literal["queued", "silent_dropped"]
    status: str
    tracking_id: Optional[str] = None
    provider: Optional[str] = None
    ability: Optional[str] = None


def extract_degradation_sentinel(result: Any) -> Optional[NormalizedSentinel]:
    """Item 48 — normalize a rotation degradation sentinel into a
    transport-agnostic :class:`NormalizedSentinel`.

    Returns ``None`` when ``result`` is not a degradation sentinel, so the
    FastAPI / Strawberry emitters can fall through to their regular response
    path. This is the single place that knows the sentinel field set; the
    emitters render the returned normalized form into their own transport.

    The queued projection reads the sentinel's own ``status`` attribute (its
    default is ``"accepted"``) rather than hard-coding a status, so both
    transports agree on the value.
    """
    if isinstance(result, QueuedForRetry):
        return NormalizedSentinel(
            kind="queued",
            status=result.status,
            tracking_id=result.tracking_id,
        )
    if isinstance(result, SilentDropped):
        return NormalizedSentinel(
            kind="silent_dropped",
            status=SILENT_DROPPED_STATUS,
            provider=result.provider,
            ability=result.ability,
        )
    return None


# Item 48 — OpenAPI surface model for QUEUE_AND_RETRY 202 responses.
class QueuedForRetryModel(BaseModel):
    """OpenAPI representation of a `QueuedForRetry` 202 response body."""

    tracking_id: str
    status: Literal["accepted"] = "accepted"


class SilentDroppedModel(BaseModel):
    """OpenAPI representation of a `SilentDropped` 200 response body."""

    status: Literal["silent_dropped"] = SILENT_DROPPED_STATUS
    provider: Optional[str] = None
    ability: Optional[str] = None


__all__ = [
    "unexpected_failure",
    "BaseExternalError",
    "TransientExternalError",
    "AuthExternalError",
    "InvalidInputExternalError",
    "RateLimitExternalError",
    "PermanentExternalError",
    "InvalidPaginationError",
    "UnsupportedOperatorError",
    "NavigationNotIncludedError",
    "RotationPolicy",
    "default_rotation_policy",
    "DegradationMode",
    "DegradationPolicy",
    "fail_fast",
    "queue_and_retry",
    "silent_drop",
    "default_degradation_policy",
    "QueuedForRetry",
    "SilentDropped",
    "SILENT_DROPPED_STATUS",
    "NormalizedSentinel",
    "extract_degradation_sentinel",
    "QueuedForRetryModel",
    "SilentDroppedModel",
]

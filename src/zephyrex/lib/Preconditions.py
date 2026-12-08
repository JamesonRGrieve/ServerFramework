# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optimistic concurrency: an entity's version, its ETag, and If-Match.

A record's version is its ``updated_at``, or its ``created_at`` when it was
never updated, in exactly the form the response body carries it (ISO 8601,
to the microsecond the application stamps). Its ETag is that version in
quotes, so a client can take it from the ``ETag`` header or copy it from any
row it holds.

A write names the version it was based on in ``If-Match``. The HTTP layer
(the generic REST routes, ``@custom_route`` routes and GraphQL mutations)
binds what the request expects with :func:`expect_versions`; the database
layer's ``update``/``delete`` claim the expectation for the row they write,
under a row lock, and refuse a stale one before writing. The binding answers
that refusal with 412 and the record as the requester may see it. A batch is
pre-checked whole by the manager, so one stale record refuses all of it.
The binding is request-scoped context rather than a parameter because writes
reach the database through manager overrides and custom-route code whose
signatures the framework does not own; a write to a row no request named is
never affected.

``IF_MATCH_REQUIRED`` (default true) refuses a bound save (PUT/PATCH/DELETE)
that names no version with 428; ``false`` accepts it. Bindings are made only
by the HTTP layer for the request's own records, so a write the server makes
on its own (background services, hooks, migrations, seeding) is never held
to it.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    Union,
)

from fastapi import HTTPException, status
from fastapi.encoders import jsonable_encoder

from zephyrex.lib.Environment import env_bool

IF_MATCH_REQUIRED_SETTING = "IF_MATCH_REQUIRED"
IF_MATCH_HEADER = "If-Match"
REQUIRED_DETAIL = "If-Match required"
STALE_DETAIL = "The record was changed since it was read"
# Timestamp fields naming a record's version, in order of preference.
VERSION_FIELDS = ("updated_at", "created_at")
# One entity-tag of an If-Match list: optionally weak, always quoted.
_ENTITY_TAG = re.compile(r'(?:W/)?"([^"]*)"')
_ANY_VERSION = "*"
# Requests that may write: a save replaces or removes a record the client
# read; any other write is an action on it.
_SAVE_METHODS = frozenset({"PUT", "PATCH", "DELETE"})
_WRITE_METHODS = _SAVE_METHODS | {"POST"}


def entity_version(entity: Any) -> Optional[str]:
    """The record's version: ``updated_at`` (else ``created_at``) serialised
    as the response body serialises it; None for a record without either."""
    for name in VERSION_FIELDS:
        if isinstance(entity, Mapping):
            value = entity.get(name)
        else:
            value = getattr(entity, name, None)
        if value:
            return value if isinstance(value, str) else str(jsonable_encoder(value))
    return None


def entity_etag(entity: Any) -> Optional[str]:
    """The record's ETag header value, ``"<version>"``."""
    version = entity_version(entity)
    return None if version is None else f'"{version}"'


def etag_headers(entity: Any) -> Dict[str, str]:
    """``{"ETag": ...}`` for the record, or no headers when it has no version."""
    etag = entity_etag(entity)
    return {} if etag is None else {"ETag": etag}


def if_match_required() -> bool:
    """Whether a bound write without If-Match is refused (428)."""
    return env_bool(IF_MATCH_REQUIRED_SETTING, default=True)


@dataclass(frozen=True)
class IfMatch:
    """A parsed If-Match: ``*`` (any current version) or a set of versions.

    Tags are compared by their opaque value: a ``W/`` prefix (as a proxy
    that compresses the body may add) and the quotes are not part of the
    version, and a bare unquoted version is accepted as copied from a row.
    """

    any_version: bool
    versions: frozenset[str]

    @classmethod
    def parse(cls, header: str) -> "IfMatch":
        value = header.strip()
        if value == _ANY_VERSION:
            return cls(any_version=True, versions=frozenset())
        tags = _ENTITY_TAG.findall(value)
        return cls(any_version=False, versions=frozenset(tags or [value]))

    def names(self, version: str) -> bool:
        """Whether this If-Match names the version (opaque value)."""
        return self.any_version or version in self.versions

    def matches(self, entity: Any) -> bool:
        """Whether the record exists at a version this If-Match names."""
        if self.any_version:
            return entity is not None
        version = entity_version(entity)
        return version is not None and self.names(version)


def none_match_hits(if_none_match: str, etag: str) -> bool:
    """Whether an If-None-Match names ``etag`` (weak comparison, RFC 9110
    13.1.2: the ``W/`` prefix is ignored; ``*`` names any current one)."""
    return IfMatch.parse(if_none_match).names(_opaque(etag))


def _opaque(etag: str) -> str:
    """An entity-tag's opaque value, without ``W/`` and quotes."""
    tags = _ENTITY_TAG.findall(etag)
    return tags[0] if tags else etag.strip()


class StaleVersionError(Exception):
    """The row is not at the version the request's If-Match names (raised by
    the database layer under the row lock, before any write). Whoever owns
    the record's visibility, the manager or the route, answers it with 412
    and the record as the requester may see it."""

    def __init__(self, table: str, entity_id: str) -> None:
        super().__init__(f"{table} {entity_id} changed since it was read")
        self.table = table
        self.entity_id = entity_id


class PreconditionError(HTTPException):
    """A refused If-Match precondition; :meth:`body` is the response body."""

    def __init__(
        self,
        status_code: int,
        message: str,
        extra: Mapping[str, Any],
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.message = message
        self.extra: Dict[str, Any] = dict(extra)

    def body(self) -> Dict[str, Any]:
        return {"detail": self.message, **jsonable_encoder(self.extra)}


class PreconditionFailed(PreconditionError):
    """412: the If-Match names a version that is no longer current.

    ``current`` is the record as the requester may see it, so the client can
    merge and retry with its ETag; a batch lists every stale id and their
    current records.
    """

    def __init__(self, current: Any, *, stale_ids: Optional[List[str]] = None) -> None:
        extra: Dict[str, Any] = {"current": current}
        headers: Optional[Dict[str, str]] = None
        if stale_ids is not None:
            extra["stale_ids"] = stale_ids
        else:
            headers = etag_headers(current) or None
        super().__init__(
            status.HTTP_412_PRECONDITION_FAILED, STALE_DETAIL, extra, headers
        )


class PreconditionRequired(PreconditionError):
    """428: If-Match is required and the write did not send one."""

    def __init__(self, *, missing_ids: Optional[List[str]] = None) -> None:
        extra = {} if missing_ids is None else {"missing_ids": missing_ids}
        super().__init__(status.HTTP_428_PRECONDITION_REQUIRED, REQUIRED_DETAIL, extra)


# How a write that takes If-Match documents its refusals in OpenAPI: the
# generated CRUD routes and ``@custom_route`` writes alike. The bodies are
# :meth:`PreconditionError.body`.
PRECONDITION_FAILED_RESPONSE: Dict[str, Any] = {
    "description": (
        "Precondition Failed: the If-Match names a version that is no longer "
        "current. The body carries `current`, the record as you may see it "
        "(a batch: `stale_ids` and their records), to merge and retry with "
        "its ETag"
    ),
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "detail": {"type": "string", "example": STALE_DETAIL},
                    "current": {},
                    "stale_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["detail"],
            }
        }
    },
}
PRECONDITION_REQUIRED_RESPONSE: Dict[str, Any] = {
    "description": (
        "Precondition Required: a save must send If-Match (unless the "
        "deployment set IF_MATCH_REQUIRED=false)"
    ),
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "detail": {"type": "string", "example": REQUIRED_DETAIL},
                    "missing_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["detail"],
            }
        }
    },
}


def precondition_responses(method: str) -> Dict[Union[int, str], Dict[str, Any]]:
    """The If-Match refusals a ``method`` write can answer with: 412 for any
    write, and 428 for a save (PUT, PATCH, DELETE). A read has none."""
    verb = method.upper()
    responses: Dict[Union[int, str], Dict[str, Any]] = {}
    if verb in _WRITE_METHODS:
        responses[status.HTTP_412_PRECONDITION_FAILED] = PRECONDITION_FAILED_RESPONSE
    if verb in _SAVE_METHODS:
        responses[status.HTTP_428_PRECONDITION_REQUIRED] = (
            PRECONDITION_REQUIRED_RESPONSE
        )
    return responses


@dataclass
class _Expectations:
    table: str
    by_id: Dict[str, Optional[IfMatch]]
    # Whether IF_MATCH_REQUIRED holds this request to naming a version: a
    # save (PUT/PATCH/DELETE) is; an action (POST) is checked only when it
    # sends one.
    may_require: bool = True
    claimed: Set[str] = field(default_factory=set)
    # Closed when the request's write ends. Work the request spawned (a task
    # or thread that copied its context) and that outlives it is the
    # server's own and holds no client version.
    open: bool = True

    def requires(self) -> bool:
        return self.may_require and if_match_required()


_expectations: ContextVar[Optional[_Expectations]] = ContextVar(
    "zephyrex_write_preconditions", default=None
)


def table_of(manager: Any) -> Optional[str]:
    """The table a logic manager writes, or None for a manager with no model.
    A manager with no model of its own that writes another's rows (an action
    manager's routes) names that table as ``versions_table``, so its routes'
    If-Match holds those rows."""
    named = getattr(manager, "versions_table", None)
    if isinstance(named, str) and named:
        return named
    try:
        return str(manager.DB.__tablename__)
    except (AttributeError, TypeError):
        return None


def _parse(header: Optional[str]) -> Optional[IfMatch]:
    return IfMatch.parse(header) if header and header.strip() else None


def save_expectation(if_match: Optional[str]) -> Optional[IfMatch]:
    """The version a save of a record held elsewhere (an upstream's) names,
    or None when it names none and need not (``IF_MATCH_REQUIRED``); 428
    when it must. For writes no table of this server's holds, so no row
    lock claims the expectation: the caller compares or forwards it."""
    parsed = _parse(if_match)
    if parsed is None and if_match_required():
        raise PreconditionRequired()
    return parsed


@contextmanager
def expect_versions(
    manager: Any,
    if_match_by_id: Mapping[str, Optional[str]],
    *,
    may_require: bool = True,
) -> Iterator[None]:
    """Bind, for the duration of a request's write, the If-Match each named
    record of ``manager``'s table is expected at (None: the request sent
    none). A stale write inside is answered with 412 carrying the record as
    ``manager.visible_current`` shows it to the requester."""
    table = table_of(manager)
    if table is None or not if_match_by_id:
        yield
        return
    by_id = {
        str(entity_id): _parse(header) for entity_id, header in if_match_by_id.items()
    }
    expectations = _Expectations(table, by_id, may_require)
    token = _expectations.set(expectations)
    try:
        yield
    except StaleVersionError as stale:
        raise PreconditionFailed(manager.visible_current(stale.entity_id)) from stale
    finally:
        expectations.open = False
        _expectations.reset(token)


def route_target_id(path_params: Mapping[str, Any]) -> Optional[str]:
    """The record a custom route's path names: its ``{id}``, else its one
    ``{..._id}`` parameter; None when the path names no single record."""
    if "id" in path_params:
        return str(path_params["id"])
    named = [value for name, value in path_params.items() if name.endswith("_id")]
    return str(named[0]) if len(named) == 1 else None


@contextmanager
def expect_route_version(
    manager: Any, method: str, path_params: Mapping[str, Any], if_match: Optional[str]
) -> Iterator[None]:
    """Bind a custom route's If-Match to the record of the route's own
    manager that its path names, for any write the route makes to it. Reads
    bind nothing; a save (PUT/PATCH/DELETE) is held to IF_MATCH_REQUIRED, an
    action (POST) only to the If-Match it sends. A path that names no single
    record (several ids, or none, as the requester's own ``/v1/user``)
    leaves the binding to the route: :func:`expect_route_record` for the
    record it writes, :func:`check_route_record` for one it acts for. A
    route whose If-Match names a record it loaded itself, whatever its path
    names, checks it with :func:`check_route_row`."""
    verb = method.upper()
    if verb not in _WRITE_METHODS:
        yield
        return
    # Every write route's If-Match, whichever record its path names, for a
    # route that checks the record it loaded (check_route_row).
    sent = _RouteIfMatch(if_match, verb in _SAVE_METHODS)
    sent_token = _route_request.set(sent)
    try:
        with _bound_route_version(manager, verb, path_params, if_match):
            yield
    finally:
        sent.open = False
        _route_request.reset(sent_token)


@contextmanager
def _bound_route_version(
    manager: Any, verb: str, path_params: Mapping[str, Any], if_match: Optional[str]
) -> Iterator[None]:
    target = route_target_id(path_params)
    if target is None:
        # The path names its record by more than one id (a membership is
        # /{team_id}/user/{user_id}) or by none (the requester's own
        # account): the route resolves it and binds it itself.
        pending = _RouteIfMatch(if_match, verb in _SAVE_METHODS)
        token = _route_if_match.set(pending)
        try:
            yield
        finally:
            pending.open = False
            _route_if_match.reset(token)
        return
    with expect_versions(
        manager, {target: if_match}, may_require=verb in _SAVE_METHODS
    ):
        yield


@dataclass
class _RouteIfMatch:
    header: Optional[str]
    may_require: bool
    # Closed when the route returns, as _Expectations.open.
    open: bool = True


_route_if_match: ContextVar[Optional[_RouteIfMatch]] = ContextVar(
    "zephyrex_route_if_match", default=None
)
# The If-Match of every running write route, its path naming one record or
# several (``_route_if_match`` is set only for the latter).
_route_request: ContextVar[Optional[_RouteIfMatch]] = ContextVar(
    "zephyrex_route_request", default=None
)


def _pending_route_if_match() -> Optional[_RouteIfMatch]:
    """The If-Match a running custom route recorded, or None outside one."""
    pending = _route_if_match.get()
    return pending if pending is not None and pending.open else None


@contextmanager
def expect_route_record(manager: Any, entity_id: str) -> Iterator[None]:
    """Hold a write to the record a custom route resolved itself to the
    request's If-Match, for a route whose path names its record by several
    ids. Outside such a request it binds nothing."""
    pending = _pending_route_if_match()
    if pending is None:
        yield
        return
    with expect_versions(
        manager, {entity_id: pending.header}, may_require=pending.may_require
    ):
        yield


def check_route_record(manager: Any, entity_id: str) -> None:
    """Hold a custom route that acts for a record without writing its row
    to the request's If-Match on that record, checked now: a password
    change is the account's, but it writes the account's credentials. 412
    with the record as the requester may see it when it has moved on, 428
    when one is required and the request sent none. Outside a route that
    recorded an If-Match it checks nothing."""
    pending = _pending_route_if_match()
    if pending is None:
        return
    if_match = _parse(pending.header)
    if if_match is None:
        if pending.may_require and if_match_required():
            raise PreconditionRequired()
        return
    current = manager.visible_current(entity_id)
    if not if_match.matches(current):
        raise PreconditionFailed(current)


def check_route_row(
    row: Any, shown: Callable[[], Any], *, required: bool = False
) -> None:
    """Hold a custom route to the request's If-Match on the record it
    loaded, checked now, before it writes anything: for a route whose If-Match
    names a record its writes do not touch, or not first (a party confirms
    the agreement by writing its own party row; a term's change bumps the
    agreement after writing the term). ``row`` is the record as the route
    read it; ``shown`` builds the record as the requester sees it, for the
    412. A save that sent none is 428 when one is required; so is an action
    that is only meaningful against the version read (``required``: a
    confirmation); any other action that sent none is not checked. Outside
    a write route it checks nothing."""
    pending = _route_request.get()
    if pending is None or not pending.open:
        return
    if_match = _parse(pending.header)
    if if_match is None:
        if (pending.may_require or required) and if_match_required():
            raise PreconditionRequired()
        return
    if not if_match.matches(row):
        raise PreconditionFailed(shown())


def route_if_match_sent() -> bool:
    """Whether the running write route was sent an If-Match."""
    pending = _route_request.get()
    return pending is not None and pending.open and _parse(pending.header) is not None


def expected_version(table: str, entity_id: str) -> Tuple[bool, Optional[IfMatch]]:
    """``(bound, if_match)`` for a record, without claiming it."""
    bound = _open_expectations()
    if bound is None or bound.table != table or entity_id not in bound.by_id:
        return False, None
    return True, bound.by_id[entity_id]


def _open_expectations() -> Optional[_Expectations]:
    """The running request write's binding, or None outside one."""
    bound = _expectations.get()
    return bound if bound is not None and bound.open else None


def missing_is_refused() -> bool:
    """Whether the bound request must name a version (IF_MATCH_REQUIRED, for
    a save)."""
    bound = _open_expectations()
    return bound is not None and bound.requires()


def claim_expected_version(table: str, entity_id: str) -> Optional[IfMatch]:
    """The If-Match the request names for this record's write, claimed once:
    a second write of the same record in the request is the server's own and
    is not held to the version the client read. Raises 428 when one is
    required and the request sent none."""
    bound, if_match = expected_version(table, entity_id)
    if not bound:
        return None
    expectations = _open_expectations()
    assert expectations is not None
    if entity_id in expectations.claimed:
        return None
    expectations.claimed.add(entity_id)
    if if_match is None and expectations.requires():
        raise PreconditionRequired()
    return if_match

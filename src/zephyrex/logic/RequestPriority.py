# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whose call goes first when a provider instance is full (AGInYourPC #27).

An instance with ``max_in_flight`` queues the calls over it
(``ProviderInFlight``). Its ``priorities`` setting says who goes ahead, from
1 (first) to 5 (last); a call no rule names is ``DEFAULT_PRIORITY``::

    {"origin": {"agent": 4, "background": 5},
     "role": {"admin": 2, "admin@<team id>": 1},
     "team": {"<team id>": 1},
     "subscription": {"<plan id>": 2, "active": 3}}

A role counts where it is held: ``"admin"`` is the role in the instance's own
team, ``"admin@<team id>"`` in the team named. Whoever makes a team is its
admin, so a role held in just any team would say nothing. An instance of no
team has no plain roles; a rule naming one is left out, with a warning.

A call that several rules name takes the most urgent of them. It is the
instance's setting, so whoever may change the instance decides.

Nobody waits for good: each step of priority is worth ``STEP_SECONDS`` of
waiting. A priority 5 call is treated as though it had arrived 40 seconds
after a priority 1 call made at the same moment, so it goes before every
call that arrives later than that, however urgent.

What a call is (``origin``) is what the code making it says, with
``calling_as`` (an agent's turn says ``agent``); else ``request`` for a
request and the jobs it starts, and ``background`` outside one. What its user
is (``role``, ``team``, and what extensions add with
``register_priority_fact``, as payment adds ``subscription``) is looked up
only when a call has to wait and a rule asks, and kept ``CACHE_SECONDS``.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
)

from zephyrex.lib.DateTimeUtils import utc_now
from zephyrex.lib.Logging import logger
from zephyrex.lib.RequestContext import get_correlation_id

PRIORITIES = "priorities"
FIRST, DEFAULT_PRIORITY, LAST = 1, 3, 5
STEP_SECONDS = 10.0
CACHE_SECONDS = 30.0
MAX_CACHED = 10_000

ORIGIN, ROLE = "origin", "role"
REQUEST, BACKGROUND, AGENT = "request", "background", "agent"

# ``{kind: {value: priority}}``, as the setting says it.
Rules = Dict[str, Dict[str, int]]
# What a user is, for one kind of rule: (registry, user id) -> values.
Fact = Callable[[Any, str], Iterable[str]]

_origin: ContextVar[Optional[str]] = ContextVar("zephyrex_call_origin", default=None)


@contextmanager
def calling_as(origin: str) -> Iterator[None]:
    """Provider calls made in the block come from ``origin``."""
    token = _origin.set(origin)
    try:
        yield
    finally:
        _origin.reset(token)


def call_origin() -> str:
    named = _origin.get()
    if named is not None:
        return named
    return BACKGROUND if get_correlation_id() is None else REQUEST


def rules_from(raw: Optional[str], team_id: Optional[str] = None) -> Rules:
    """The setting's rules, for an instance of team ``team_id``; one that
    cannot be read is left out, with a warning, and the rest still apply."""
    if raw is None or not str(raw).strip():
        return {}
    try:
        given = json.loads(raw)
    except ValueError:
        given = None
    if not isinstance(given, dict):
        logger.warning("ignoring a provider instance's priorities: not a JSON object")
        return {}
    rules: Rules = {}
    for kind, values in given.items():
        for value, priority in (values if isinstance(values, dict) else {}).items():
            if kind == ROLE and "@" not in value:
                if team_id is None:
                    logger.warning(
                        "ignoring a provider instance's priority for role "
                        f"{value!r}: the instance has no team; name one, as in "
                        f"'{value}@<team id>'"
                    )
                    continue
                value = _role_in(value, team_id)
            if type(priority) is int and FIRST <= priority <= LAST:
                rules.setdefault(kind, {})[value] = priority
            else:
                logger.warning(
                    f"ignoring a provider instance's priority for {kind} "
                    f"{value!r}: not a whole number from {FIRST} to {LAST}"
                )
    return rules


def _memberships(registry: Any, user_id: str) -> Iterable[Any]:
    from zephyrex.logic.BLL_Auth import UserTeamModel
    from zephyrex.logic.RootAccess import live_rows

    return live_rows(
        UserTeamModel,
        registry,
        where=lambda db: [
            db.user_id == user_id,
            db.enabled.is_(True),
            db.expires_at.is_(None) | (db.expires_at > utc_now()),
        ],
    )


def _role_in(role: str, team_id: str) -> str:
    return f"{role}@{team_id}"


def _teams(registry: Any, user_id: str) -> Iterable[str]:
    return [str(seat.team_id) for seat in _memberships(registry, user_id)]


def _roles(registry: Any, user_id: str) -> Iterable[str]:
    """The user's roles, each with the team it is held in."""
    from zephyrex.logic.BLL_Auth import RoleModel
    from zephyrex.logic.RootAccess import live_rows

    seats = list(_memberships(registry, user_id))
    if not seats:
        return []
    held = {seat.role_id for seat in seats}
    roles = live_rows(RoleModel, registry, where=lambda db: [db.id.in_(held)])
    names = {str(role.id): str(role.name) for role in roles}
    return [
        _role_in(names[str(seat.role_id)], str(seat.team_id))
        for seat in seats
        if str(seat.role_id) in names
    ]


_fact_registry: Dict[str, Fact] = {"team": _teams, ROLE: _roles}
_cache: Dict[Tuple[int, str, str], Tuple[float, FrozenSet[str]]] = {}
_lock = threading.Lock()


def register_priority_fact(kind: str, fact: Fact) -> None:
    """Let instances' rules ask about ``kind``, answered by ``fact``."""
    _fact_registry[kind] = fact


def _fact(registry: Any, kind: str, user_id: str) -> FrozenSet[str]:
    fact = _fact_registry.get(kind)
    if fact is None:
        return frozenset()
    key, now = (id(registry), kind, user_id), time.monotonic()
    with _lock:
        known = _cache.get(key)
    if known is not None and now - known[0] < CACHE_SECONDS:
        return known[1]
    try:
        found = frozenset(fact(registry, user_id))
    except Exception as error:  # noqa: BLE001 - an order is no reason to fail a call
        logger.warning(f"a call's {kind} could not be read for its priority: {error}")
        return frozenset()
    with _lock:
        if len(_cache) >= MAX_CACHED:
            _cache.clear()
        _cache[key] = (now, found)
    return found


def priority_of(
    rules: Rules, origin: str, registry: Any, user_id: Optional[str]
) -> int:
    """The most urgent priority ``rules`` give the call. Reads the database:
    call it off the event loop."""
    given: List[int] = []
    for kind, values in rules.items():
        if kind == ORIGIN:
            found = frozenset({origin})
        elif user_id:
            found = _fact(registry, kind, str(user_id))
        else:
            continue
        given.extend(values[value] for value in found & values.keys())
    return min(given, default=DEFAULT_PRIORITY)

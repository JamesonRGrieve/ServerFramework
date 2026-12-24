# SPDX-License-Identifier: AGPL-3.0-or-later
"""A request reaches its routes without being tested against every other one.

FastAPI keeps each included router nested and, on every request, walks the
app's routers in order, testing each route's pattern (and saving and
restoring two scope keys per route) until one matches. In an app with every
extension that is 1112 routes in 187 routers: a late route such as
``GET /v1/user`` took about 4.5 ms to match, and a path no route serves about
5 ms (route-bench-1, 2026-12-23; RPG measured route matching at 15% of an
authenticated GET).

``index_routes(app)`` gives each top-level included router a guard on its
``matches``: the literal leading path segments of its routes (up to
``DEPTH``, stopping at the first segment holding a parameter). A request
whose path starts with none of them cannot match any of the router's routes,
so the guard answers ``Match.NONE`` without asking FastAPI; any other request
goes to FastAPI's own ``matches``, so what matches, and a 405 for a path
served under another method, are unchanged. ``app.routes``, the OpenAPI
document and ``iter_route_contexts`` see the routers as they were.

The path is read as Starlette's route matching reads it (``get_route_path``),
so an app served under a ``root_path`` (rpg's ``/api``) is guarded too: the
guard used to stand aside for any request with a root path, so behind one it
saved nothing (rpg's dev CT still spent a quarter of GET user finding the
route, profile of 2026-12-24).

A router is left unguarded when any of its routes has no path, or when it (or
a router inside it) serves frontend or other low-priority routes. A guarded
router whose own routes change after indexing drops its guard."""

from __future__ import annotations

from typing import Any, Callable, FrozenSet, Optional, Tuple

from fastapi.routing import iter_route_contexts
from starlette._utils import get_route_path
from starlette.routing import Match

# How many leading segments a key holds: enough to tell "/v1/user" from
# "/v1/team", which share their first.
DEPTH = 2
GUARD_ATTR = "_zephyrex_route_guard"

Key = Tuple[str, ...]


def route_key(path: str) -> Key:
    """The literal leading segments of a route's path, up to ``DEPTH``."""
    key: list[str] = []
    for segment in path.split("/"):
        if not segment:
            continue
        if "{" in segment or len(key) == DEPTH:
            break
        key.append(segment)
    return tuple(key)


def request_key(path: str) -> Key:
    """A request path's first ``DEPTH`` segments, empty ones kept."""
    return tuple(path.split("/")[1 : DEPTH + 1])


def may_match(keys: FrozenSet[Key], path: str) -> bool:
    """Whether a route with one of ``keys`` could match ``path``: the path
    starts with one of them, segment for segment."""
    segments = request_key(path)
    return any(segments[:n] in keys for n in range(len(segments), -1, -1))


def _low_priority(router: Any, seen: Optional[set] = None) -> bool:
    """Whether ``router`` or a router included in it holds frontend or other
    low-priority routes, which ``iter_route_contexts`` doesn't list."""
    seen = set() if seen is None else seen
    if id(router) in seen:
        return False
    seen.add(id(router))
    if getattr(router, "_low_priority_routes", None):
        return True
    for route in getattr(router, "routes", None) or []:
        inner = getattr(route, "original_router", None)
        if inner is not None and _low_priority(inner, seen):
            return True
    return False


def router_keys(entry: Any) -> Optional[FrozenSet[Key]]:
    """The keys of every route ``entry`` serves, or ``None`` when it can't be
    guarded."""
    router = getattr(entry, "original_router", None)
    if router is None or _low_priority(router):
        return None
    keys = set()
    for context in iter_route_contexts([entry]):
        path = getattr(context, "path", None)
        if not isinstance(path, str) or not path.startswith("/"):
            return None
        keys.add(route_key(path))
    return frozenset(keys) if keys else None


def _guard(
    entry: Any, keys: FrozenSet[Key], version: Any
) -> Callable[[Any], Tuple[Match, Any]]:
    unguarded = type(entry).matches.__get__(entry)
    router = entry.original_router

    def matches(scope: Any) -> Tuple[Match, Any]:
        if (
            scope.get("type") in ("http", "websocket")
            and "path" in scope
            and getattr(router, "_routes_version", None) == version
            and not may_match(keys, get_route_path(scope))
        ):
            return Match.NONE, {}
        result: Tuple[Match, Any] = unguarded(scope)
        return result

    return matches


def index_routes(app: Any) -> int:
    """Guard each top-level included router of ``app``; say how many. Safe to
    call again after routes are added: each router is indexed afresh."""
    guarded = 0
    for entry in list(getattr(app.router, "routes", None) or []):
        if getattr(entry, "original_router", None) is None:
            continue
        entry.__dict__.pop("matches", None)
        keys = router_keys(entry)
        if keys is None or () in keys:
            continue
        version = getattr(entry.original_router, "_routes_version", None)
        entry.matches = _guard(entry, keys, version)
        setattr(entry, GUARD_ATTR, keys)
        guarded += 1
    return guarded

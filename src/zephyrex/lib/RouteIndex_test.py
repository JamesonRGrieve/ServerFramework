# SPDX-License-Identifier: AGPL-3.0-or-later
"""lib.RouteIndex: a request is tested only against the routers whose paths
it could match, and matches exactly what it matched before."""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

from fastapi import APIRouter, FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import Match

from zephyrex.lib.RouteIndex import (
    GUARD_ATTR,
    index_routes,
    may_match,
    request_key,
    route_key,
)


def _scope(path: str, method: str = "GET", **extra: Any) -> dict:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "headers": [],
        "query_string": b"",
    }
    scope.update(extra)
    return scope


def _first(app: Any, scope: dict, guarded: bool) -> Tuple[Match, Optional[Any]]:
    """FastAPI's own walk over the app's routes: the first full match, else
    the first partial one. ``guarded=False`` asks each route's own
    ``matches``, past any guard."""
    partial = None
    for route in app.router.routes:
        if guarded:
            match, _ = route.matches(dict(scope))
        else:
            match, _ = type(route).matches(route, dict(scope))
        if match == Match.FULL:
            return match, route
        if match == Match.PARTIAL and partial is None:
            partial = route
    return (Match.PARTIAL, partial) if partial is not None else (Match.NONE, None)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "1", path)


def test_keys_stop_at_a_parameter_and_at_the_depth() -> None:
    assert route_key("/v1/user") == ("v1", "user")
    assert route_key("/v1/user/{id}/team") == ("v1", "user")
    assert route_key("/v1/{resource}") == ("v1",)
    assert route_key("/{anything}") == ()
    assert route_key("/v1/user{suffix}") == ("v1",)
    assert route_key("/health") == ("health",)
    assert route_key("/") == ()
    assert request_key("/v1/user/") == ("v1", "user")
    assert request_key("/v1") == ("v1",)


def test_a_path_may_match_only_keys_it_starts_with() -> None:
    keys = frozenset({("v1", "user"), ("health",)})
    assert may_match(keys, "/v1/user")
    assert may_match(keys, "/v1/user/abc/team")
    assert may_match(keys, "/health")
    assert not may_match(keys, "/v1/team")
    assert not may_match(keys, "/v1/username")
    assert not may_match(keys, "/v1")
    assert may_match(frozenset({("v1",)}), "/v1/anything")


def test_every_route_of_the_app_matches_as_it_did_unguarded(server) -> None:
    """Every route the server app serves, a wrong method on each and paths
    no route serves: the guarded walk picks what FastAPI's own picks."""
    app = server.app
    guarded = [r for r in app.router.routes if getattr(r, GUARD_ATTR, None)]
    assert len(guarded) > 10, len(guarded)

    contexts = [
        c
        for c in iter_route_contexts(app.routes)
        if getattr(c, "methods", None) and isinstance(getattr(c, "path", None), str)
    ]
    assert len(contexts) > 100, len(contexts)
    full = 0
    for context in contexts:
        assert context.path is not None and context.methods
        path = _concrete(context.path)
        for method in (sorted(context.methods)[0], "PATCH", "TRACE"):
            scope = _scope(path, method)
            want = _first(app, scope, guarded=False)
            assert _first(app, scope, guarded=True) == want, (method, path)
            full += want[0] == Match.FULL
            # Served under a root path, as rpg serves under /api.
            rooted = _scope("/api" + path, method, root_path="/api")
            assert _first(app, rooted, guarded=True) == _first(
                app, rooted, guarded=False
            ), (method, "/api" + path)
    assert full > 100, full

    for path in ("/no/such/route", "/v1/no-such-resource", "/v1", "/", "/v1/user/"):
        scope = _scope(path)
        assert _first(app, scope, guarded=True) == _first(app, scope, guarded=False)

    match, route = _first(app, _scope("/v1/user"), guarded=True)
    assert match == Match.FULL and getattr(route, GUARD_ATTR, None), route


def _small_app() -> Tuple[FastAPI, APIRouter]:
    app = FastAPI()
    users = APIRouter(prefix="/v1/user")

    @users.get("")
    def list_users() -> dict:
        return {"route": "users"}

    @users.get("/{user_id}")
    def get_user(user_id: str) -> dict:
        return {"route": "user", "id": user_id}

    teams = APIRouter(prefix="/v1/team")

    @teams.get("")
    def list_teams() -> dict:
        return {"route": "teams"}

    app.include_router(users)
    app.include_router(teams)
    return app, users


def test_a_small_app_still_answers_every_route_and_a_405() -> None:
    app, _ = _small_app()
    assert index_routes(app) == 2
    client = TestClient(app)
    assert client.get("/v1/user").json() == {"route": "users"}
    assert client.get("/v1/user/7").json() == {"route": "user", "id": "7"}
    assert client.get("/v1/team").json() == {"route": "teams"}
    assert client.post("/v1/team").status_code == 405
    assert client.get("/v1/nothing").status_code == 404


def test_a_guard_answers_without_asking_fastapi(monkeypatch) -> None:
    """A request no route of a guarded router could match never reaches that
    router's own ``matches``; one that could does."""
    from fastapi.routing import _IncludedRouter

    calls: list = []
    real = _IncludedRouter.matches

    def counting(self: Any, scope: Any) -> Any:
        calls.append((self.original_router.prefix, scope["path"]))
        return real(self, scope)

    monkeypatch.setattr(_IncludedRouter, "matches", counting)
    app, _ = _small_app()
    index_routes(app)
    users, teams = (r for r in app.router.routes if getattr(r, GUARD_ATTR, None))
    assert teams.matches(_scope("/v1/user")) == (Match.NONE, {})
    assert calls == []
    assert users.matches(_scope("/v1/user"))[0] == Match.FULL
    assert calls == [("/v1/user", "/v1/user")]


def test_a_route_added_after_indexing_is_reached() -> None:
    """A router whose routes change drops its guard: its keys may not cover
    the new route."""
    app, _ = _small_app()
    ops = APIRouter()
    ops.add_api_route("/health", lambda: {"route": "health"}, methods=["GET"])
    app.include_router(ops)
    assert index_routes(app) == 3
    client = TestClient(app)
    assert client.get("/ready").status_code == 404

    ops.add_api_route("/ready", lambda: {"route": "ready"}, methods=["GET"])
    assert client.get("/ready").json() == {"route": "ready"}
    assert index_routes(app) == 3  # indexed afresh, with the new key
    assert client.get("/ready").json() == {"route": "ready"}
    assert client.get("/health").json() == {"route": "health"}


def test_a_router_with_frontend_routes_is_not_guarded(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<p>hi</p>")
    app, _ = _small_app()
    site = APIRouter()
    site.frontend("/", directory=str(tmp_path))
    app.include_router(site)
    assert index_routes(app) == 2
    assert TestClient(app).get("/").status_code == 200


def test_a_root_path_is_stripped_as_routing_strips_it() -> None:
    """An app served under a root path (rpg's /api) is guarded too, and
    answers what FastAPI's own walk answers, for paths under the root path
    and paths outside it."""
    app, _ = _small_app()
    index_routes(app)
    users, teams = (r for r in app.router.routes if getattr(r, GUARD_ATTR, None))
    for path in ("/api/v1/user", "/api/v1/user/7", "/api/v1/team", "/v1/user", "/api"):
        scope = _scope(path, root_path="/api")
        for router in (users, teams):
            assert router.matches(dict(scope)) == type(router).matches(
                router, dict(scope)
            ), (path, getattr(router, "original_router", None))
    assert teams.matches(_scope("/api/v1/user", root_path="/api")) == (Match.NONE, {})
    assert users.matches(_scope("/api/v1/user", root_path="/api"))[0] == Match.FULL


def test_a_root_path_request_never_reaches_routers_it_cannot_match(
    monkeypatch,
) -> None:
    from fastapi.routing import _IncludedRouter

    calls: list = []
    real = _IncludedRouter.matches

    def counting(self: Any, scope: Any) -> Any:
        calls.append(self.original_router.prefix)
        return real(self, scope)

    monkeypatch.setattr(_IncludedRouter, "matches", counting)
    app, _ = _small_app()
    index_routes(app)
    client = TestClient(app, root_path="/api")
    assert client.get("/v1/team").json() == {"route": "teams"}
    assert "/v1/user" not in calls, calls
    assert client.get("/v1/user/7").json() == {"route": "user", "id": "7"}
    assert client.get("/v1/nothing").status_code == 404

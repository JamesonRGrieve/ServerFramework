# SPDX-License-Identifier: AGPL-3.0-or-later
"""A request verifies its requester once: the token's session is checked as
not revoked once per request (never zero times), the requester's row is
read once for every manager the request builds, and nothing is remembered
past the request, so a revocation takes effect on the next one.

Statement counts are on the routes SF Data traced (2026-12-04): each was
re-reading the ``session`` row about 2.7 times and the ``user`` row about 3
times per request."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.lib.Environment import env
from zephyrex.logic import RequestAuth
from zephyrex.logic.BLL_Auth import UserManager, UserModel
from zephyrex.logic.BLL_Auth._shared import _session_hooks
from zephyrex.logic.RequestAuth import (
    ROOT_KEY,
    SERVER_KEY,
    acts_as_root_itself,
    forget_session,
    remember_authentication,
    remember_requester,
    remember_session,
    remembered_requester,
    request_auth_scope,
    session_verified,
)
from zephyrex.testing.factories import create_user

# Where the counts are written for a landing request's before/after numbers.
MEASURE_OUT = os.environ.get("ZX_REQUEST_SQL_OUT", "")


# ---- the memo itself -----------------------------------------------------------------


def test_outside_a_request_nothing_is_remembered() -> None:
    remember_session("jti-1")
    remember_requester("u-1", object())
    assert not session_verified("jti-1")
    assert remembered_requester("u-1") is None


def test_a_request_remembers_until_it_ends() -> None:
    row = object()
    with request_auth_scope():
        remember_session("jti-1")
        remember_requester("u-1", row)
        assert session_verified("jti-1") and not session_verified("jti-2")
        assert remembered_requester("u-1") is row
    assert not session_verified("jti-1")
    assert remembered_requester("u-1") is None
    with request_auth_scope():
        assert not session_verified("jti-1"), "one request's memo reached the next"


def test_a_task_outliving_its_request_verifies_again() -> None:
    """A task copies the request's context (DetachedStreams, a background
    job): once the request is over, its memo is closed for that task too."""

    async def main() -> Dict[str, bool]:
        seen: Dict[str, bool] = {}
        request_over = asyncio.Event()

        async def outliving() -> None:
            seen["during"] = session_verified("jti-1")
            await request_over.wait()
            seen["after"] = session_verified("jti-1")
            remember_session("jti-1")
            seen["kept_after"] = session_verified("jti-1")

        with request_auth_scope():
            remember_session("jti-1")
            task = asyncio.ensure_future(outliving())
            await asyncio.sleep(0)
        request_over.set()
        await task
        return seen

    seen = asyncio.run(main())
    assert seen == {"during": True, "after": False, "kept_after": False}


def test_forgetting_a_session_checks_it_again() -> None:
    with request_auth_scope():
        remember_session("jti-1")
        remember_session("jti-2")
        forget_session("jti-1")
        assert not session_verified("jti-1") and session_verified("jti-2")
        forget_session()
        assert not session_verified("jti-2")


# ---- ROOT itself ---------------------------------------------------------------------


def test_root_is_itself_only_by_its_own_key_or_outside_any_request() -> None:
    root = env("ROOT_ID")
    assert acts_as_root_itself(root), "server code outside a request"
    for not_root in (env("SYSTEM_ID"), "someone", "", None):
        assert not acts_as_root_itself(not_root)
    for kind, issued_at in (
        (SERVER_KEY, None),
        ("api_key", None),
        ("session", 1.0),
    ):
        with request_auth_scope():
            assert not acts_as_root_itself(root), "nothing presented yet"
            remember_authentication(kind, issued_at)
            assert not acts_as_root_itself(root), kind
    with request_auth_scope():
        remember_authentication(ROOT_KEY, None)
        assert acts_as_root_itself(root)
        assert not acts_as_root_itself(env("SYSTEM_ID"))


def test_a_task_outliving_a_request_is_not_root_itself() -> None:
    """Its request is over, so nothing says who asked: not the same as
    server code no request started."""

    async def main() -> bool:
        over = asyncio.Event()

        async def outliving() -> bool:
            await over.wait()
            return acts_as_root_itself(env("ROOT_ID"))

        with request_auth_scope():
            remember_authentication("session", 1.0)
            task = asyncio.ensure_future(outliving())
            await asyncio.sleep(0)
        over.set()
        return await task

    assert asyncio.run(main()) is False


# ---- the revocation check ------------------------------------------------------------


@contextmanager
def _counting_enforce(revoked: bool = False) -> Iterator[List[str]]:
    """The auth_session enforce hook replaced by a counter (refusing when
    ``revoked``), restored afterwards."""
    calls: List[str] = []
    saved = _session_hooks["enforce_not_revoked"]

    def enforce(payload: Dict[str, Any], model_registry: Any, db: Any) -> None:
        calls.append(payload["jti"])
        if revoked:
            raise HTTPException(status_code=401, detail="Session revoked")

    _session_hooks["enforce_not_revoked"] = enforce
    try:
        yield calls
    finally:
        _session_hooks["enforce_not_revoked"] = saved


@pytest.fixture
def no_entity_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    import zephyrex.logic.AbstractLogicManager.manager as manager_module

    monkeypatch.setattr(manager_module, "_entity_cache", None)


def test_revocation_is_checked_once_per_request(no_entity_cache: None) -> None:
    payload = {"jti": "jti-once", "sub": "u"}
    with _counting_enforce() as calls:
        with request_auth_scope():
            UserManager._enforce_session_not_revoked(payload, None)
            UserManager._enforce_session_not_revoked(payload, None)
        assert calls == ["jti-once"]
        with request_auth_scope():
            UserManager._enforce_session_not_revoked(payload, None)
        assert calls == ["jti-once", "jti-once"], "the next request was not checked"
        UserManager._enforce_session_not_revoked(payload, None)
        UserManager._enforce_session_not_revoked(payload, None)
        assert len(calls) == 4, "outside a request every call must check"


def test_a_revoked_session_is_refused_every_time(no_entity_cache: None) -> None:
    payload = {"jti": "jti-revoked", "sub": "u"}
    with _counting_enforce(revoked=True) as calls:
        with request_auth_scope():
            for _ in range(2):
                with pytest.raises(HTTPException) as refused:
                    UserManager._enforce_session_not_revoked(payload, None)
                assert refused.value.status_code == 401
            assert not session_verified("jti-revoked")
    assert calls == ["jti-revoked", "jti-revoked"]


def test_a_token_without_jti_is_refused_inside_a_request() -> None:
    with request_auth_scope():
        remember_session("")
        with pytest.raises(HTTPException) as refused:
            UserManager._enforce_session_not_revoked({"sub": "u"}, None)
    assert refused.value.status_code == 401


# ---- the requester row ---------------------------------------------------------------


@contextmanager
def _selects(
    *tables: str, requester: Optional[Tuple[str, str]] = None
) -> Iterator[Dict[str, int]]:
    """Reads (a SELECT, or a WITH that opens one) of each of ``tables``,
    counted while the block runs.
    With ``requester`` (a table and an id), ``counts["requester"]`` counts
    the SELECTs from that table bound to that id."""
    patterns = {
        table: re.compile(rf'\bfrom\s+"?{re.escape(table)}"?(\s|$|,|\))')
        for table in tables
    }
    if requester is not None:
        patterns.setdefault(
            requester[0],
            re.compile(rf'\bfrom\s+"?{re.escape(requester[0])}"?(\s|$|,|\))'),
        )
    counts = {table: 0 for table in tables}
    counts["all"] = counts["requester"] = 0

    def before(
        conn: Any, cursor: Any, statement: str, parameters: Any, *rest: Any
    ) -> None:
        lowered = statement.lower().strip()
        counts["all"] += 1
        # A read can open with a CTE: a WITH that reads users is still a
        # users read (zxs-diag-2 found one hidden that way).
        if not lowered.startswith(("select", "with")):
            return
        for table, pattern in patterns.items():
            if not pattern.search(lowered):
                continue
            if table in counts:
                counts[table] += 1
            if requester is not None and table == requester[0]:
                if requester[1] in repr(parameters):
                    counts["requester"] += 1

    event.listen(Engine, "before_cursor_execute", before)
    try:
        yield counts
    finally:
        event.remove(Engine, "before_cursor_execute", before)


def test_the_read_counter_counts_a_read_that_opens_with_a_cte() -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text('CREATE TABLE "users" (id TEXT)'))
        with _selects("users") as counts:
            conn.execute(text('SELECT id FROM "users"'))
            conn.execute(
                text('WITH found AS (SELECT id FROM "users") SELECT * FROM found')
            )
            conn.execute(text("INSERT INTO users (id) VALUES ('x')"))
    assert counts["users"] == 2


def _user_table(model_registry: Any) -> str:
    return str(UserModel.DB(model_registry.DB.manager.Base).__tablename__)


def test_a_request_reads_its_requester_once(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    from zephyrex.logic.BLL_Auth import RoleManager, TeamManager

    user = create_user(server)
    table = _user_table(model_registry)
    with request_auth_scope():
        with _selects(table) as counts:
            TeamManager(requester_id=user.id, model_registry=model_registry)
            RoleManager(requester_id=user.id, model_registry=model_registry)
            TeamManager(requester_id=user.id, model_registry=model_registry)
    assert counts[table] == 1
    with _selects(table) as counts:
        TeamManager(requester_id=user.id, model_registry=model_registry)
        TeamManager(requester_id=user.id, model_registry=model_registry)
    assert counts[table] >= 2, "outside a request every manager reads its requester"


def test_a_user_written_in_the_request_is_read_afresh(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    user = create_user(server)
    with request_auth_scope():
        first = UserManager(requester_id=user.id, model_registry=model_registry)
        stale = first.requester
        first.update(id=user.id, display_name="Renamed In Request")
        # The pre-write row is never served again (a manager the update
        # itself builds may remember the fresh one).
        assert remembered_requester(user.id) is not stale
        second = UserManager(requester_id=user.id, model_registry=model_registry)
        assert second.requester is not stale
        assert getattr(second.requester, "display_name", None) == "Renamed In Request"


def test_verify_request_token_remembers_the_session(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    """The middleware's async check runs the revocation check (off the loop)
    and the auth dependency's then skips it; a bad token is refused."""
    import jwt as pyjwt

    user = create_user(server)
    payload = UserManager._decode_jwt(user.jwt)

    async def main() -> Dict[str, Any]:
        with _counting_enforce() as calls:
            with request_auth_scope():
                claims = await RequestAuth.verify_request_token(
                    user.jwt, model_registry
                )
                UserManager._enforce_session_not_revoked(claims, model_registry)
            with pytest.raises(pyjwt.InvalidTokenError):
                await RequestAuth.verify_request_token("not-a-token", model_registry)
        return {"claims": claims, "calls": calls}

    seen = asyncio.run(main())
    assert seen["claims"]["sub"] == payload["sub"]
    assert seen["calls"] == [payload["jti"]]


def test_verify_request_token_refuses_a_revoked_session(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    user = create_user(server)

    async def main() -> None:
        with _counting_enforce(revoked=True):
            with request_auth_scope():
                with pytest.raises(HTTPException) as refused:
                    await RequestAuth.verify_request_token(user.jwt, model_registry)
                assert refused.value.status_code == 401
                assert not session_verified(UserManager._decode_jwt(user.jwt)["jti"])

    asyncio.run(main())


# ---- whole requests ------------------------------------------------------------------


def _session_table(model_registry: Any) -> str:
    from zephyrex.extensions.auth_session.BLL_Session import SessionModel

    return str(SessionModel.DB(model_registry.DB.manager.Base).__tablename__)


def _routes(server: Any, admin: Any) -> List[Any]:
    team_id = server.post(
        "/v1/team",
        json={"team": {"name": f"memo-{uuid.uuid4().hex[:8]}", "description": "m"}},
        headers={"Authorization": f"Bearer {admin.jwt}"},
    ).json()["team"]["id"]
    return [
        (
            "POST /v1/invitation",
            "post",
            "/v1/invitation",
            {"invitation": {"team_id": team_id, "role_id": env("USER_ROLE_ID")}},
        ),
        (
            "POST /v1/role",
            "post",
            "/v1/role",
            {
                "role": {
                    "name": f"memo_{uuid.uuid4().hex[:8]}",
                    "friendly_name": "Memo",
                    "team_id": team_id,
                    "parent_id": env("USER_ROLE_ID"),
                }
            },
        ),
        (
            "POST /v1/team",
            "post",
            "/v1/team",
            {"team": {"name": f"memo-{uuid.uuid4().hex[:8]}", "description": "m"}},
        ),
        ("GET /v1/team/{id}", "get", f"/v1/team/{team_id}", None),
        ("GET /v1/team", "get", "/v1/team", None),
        ("GET /v1/user", "get", "/v1/user", None),
    ]


def _measure(server: Any, model_registry: Any) -> Dict[str, Dict[str, int]]:
    """``session`` and ``user`` reads, the reads of the requester's own
    ``user`` row, and all statements, per traced route."""
    admin = create_user(server)
    sessions, users = _session_table(model_registry), _user_table(model_registry)
    headers = {"Authorization": f"Bearer {admin.jwt}"}
    measured: Dict[str, Dict[str, int]] = {}
    for name, method, path, body in _routes(server, admin):
        with _selects(sessions, users, requester=(users, str(admin.id))) as counts:
            kwargs: Dict[str, Any] = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            response = getattr(server, method)(path, **kwargs)
        assert response.status_code < 300, (name, response.status_code, response.text)
        measured[name] = {
            "session": counts[sessions],
            "user": counts[users],
            "requester": counts["requester"],
            "all": counts["all"],
        }
    if MEASURE_OUT:
        with open(MEASURE_OUT, "a", encoding="utf-8") as out:
            out.write(json.dumps(measured) + "\n")
    return measured


def test_every_route_checks_its_session(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    """Never zero times: every authenticated request reads its session."""
    for name, counts in _measure(server, model_registry).items():
        assert counts["session"] >= 1, (name, counts)


def test_each_route_checks_its_session_once(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    """The six traced routes: one ``session`` read per request, and the
    requester's ``user`` row read once, by the auth dependency; the managers
    reuse the row it read. Two routes read one more ``user`` row, each for a
    reason of its own:

    - ``POST /v1/team`` reads ROOT's row: the server adds the creator as the
      team's admin through a manager acting as ROOT.
    - ``GET /v1/user`` reads the requester's row again as the resource the
      route returns."""
    measured = _measure(server, model_registry)
    reads = {
        name: (counts["session"], counts["user"], counts["requester"])
        for name, counts in measured.items()
    }
    assert reads == {
        "POST /v1/invitation": (1, 1, 1),
        "POST /v1/role": (1, 1, 1),
        "POST /v1/team": (1, 2, 1),
        "GET /v1/team/{id}": (1, 1, 1),
        "GET /v1/team": (1, 1, 1),
        "GET /v1/user": (1, 2, 2),
    }, measured


def test_a_revoked_session_is_refused_on_the_next_request(
    server: Any, no_entity_cache: None
) -> None:
    user = create_user(server)
    headers = {"Authorization": f"Bearer {user.jwt}"}
    assert server.get("/v1/user", headers=headers).status_code == 200
    assert server.post("/v1/user/logout", headers=headers).status_code < 300
    assert server.get("/v1/user", headers=headers).status_code == 401


def test_a_manager_reuses_the_requester_the_auth_dependency_read(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    """The route's auth dependency read the requester's row and kept it to
    itself: the route's first manager read the same row again (sf-logic-24's
    trace: every traced route, one extra users read)."""
    from zephyrex.logic.BLL_Auth import TeamManager

    user = create_user(server)
    table = _user_table(model_registry)
    with request_auth_scope():
        UserManager.auth(model_registry, authorization=f"Bearer {user.jwt}")
        with _selects(table) as counts:
            teams = TeamManager(requester_id=user.id, model_registry=model_registry)
        assert counts[table] == 0
        assert teams.requester.id == user.id
        assert teams.requester.email == user.email


def test_what_the_auth_dependency_returns_is_unchanged(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    """Called again in the same request, it still answers with the live row."""
    user = create_user(server)
    with request_auth_scope():
        first = UserManager.auth(model_registry, authorization=f"Bearer {user.jwt}")
        again = UserManager.auth(model_registry, authorization=f"Bearer {user.jwt}")
    assert first.id == again.id == user.id
    assert again.email == user.email


def test_a_deactivated_requester_is_not_handed_on(
    server: Any, model_registry: Any, no_entity_cache: None
) -> None:
    user = create_user(server)
    UserManager(requester_id=env("ROOT_ID"), model_registry=model_registry).update(
        id=user.id, active=False
    )
    with request_auth_scope():
        with pytest.raises(HTTPException):
            UserManager.auth(model_registry, authorization=f"Bearer {user.jwt}")
        assert remembered_requester(user.id) is None

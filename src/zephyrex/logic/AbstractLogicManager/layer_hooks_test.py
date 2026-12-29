# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hooks on database operations (``hook_db``) and REST routes (``hook_route``)."""

import uuid
from typing import Any, Callable, Iterator, List, Optional, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager import (
    NON_BLOCKING_HOOK_FAILURES,
    DBHookContext,
    HookTiming,
    RouteHookContext,
    hook_db,
    hook_route,
)
from zephyrex.logic.AbstractLogicManager.hooks import _owning_extension
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.pydantic2.fastapi.routes_test import OwnerManager, WidgetManager, _client


@pytest.fixture(autouse=True)
def _leave_no_hooks() -> Iterator[None]:
    WidgetManager.rows.clear()
    yield
    WidgetManager.rows.clear()
    for manager in (TeamManager, WidgetManager):
        registry = manager._hook_registry
        for key in [name for name in registry.hooks if ":" in name]:
            del registry.hooks[key]
        registry._invalidate()


def _teams(model_registry: Any) -> TeamManager:
    return TeamManager(requester_id=env("ROOT_ID"), model_registry=model_registry)


def _name() -> str:
    return f"layer {uuid.uuid4().hex[:10]}"


class TestDatabase:
    def test_a_before_hook_may_change_what_is_written(self, model_registry) -> None:
        @hook_db(TeamManager, "create")
        def shout(context: DBHookContext) -> None:
            context.kwargs["name"] = context.kwargs["name"].upper()

        name = _name()
        assert _teams(model_registry).create(name=name).name == name.upper()

    def test_a_before_hook_that_raises_stops_the_write(self, model_registry) -> None:
        @hook_db(TeamManager, "create", timing="before")
        def refuse(context: DBHookContext) -> None:
            raise HTTPException(status_code=409, detail="not today")

        name = _name()
        with pytest.raises(HTTPException) as refused:
            _teams(model_registry).create(name=name)
        assert refused.value.status_code == 409
        assert not _teams(model_registry).list(name=name)

    def test_an_after_hook_sees_every_operation(self, model_registry) -> None:
        seen: List[Tuple[str, str]] = []

        @hook_db(TeamManager, timing=HookTiming.AFTER)
        def note(context: DBHookContext) -> None:
            assert context.result is not None or context.method_name == "delete"
            seen.append((context.method_name, context.requester_id))

        teams = _teams(model_registry)
        team = teams.create(name=_name())
        teams.get(id=team.id)
        teams.list(name=team.name)
        teams.update(team.id, name=_name())
        teams.delete(team.id)
        done = {operation for operation, _ in seen}
        assert {"create", "get", "list", "update", "delete"} <= done
        assert {who for _, who in seen} == {env("ROOT_ID")}

    def test_a_failing_after_hook_leaves_the_write_alone(self, model_registry) -> None:
        @hook_db(TeamManager, "create", timing="after")
        def broken_db_note(context: DBHookContext) -> None:
            raise RuntimeError("log is full")

        name = _name()
        assert _teams(model_registry).create(name=name).name == name
        assert any("broken_db_note" in key for key in NON_BLOCKING_HOOK_FAILURES)

    def test_an_after_hook_waits_for_the_commit(self, model_registry) -> None:
        ran: List[str] = []

        @hook_db(TeamManager, "create", timing="after")
        def note(context: DBHookContext) -> None:
            ran.append(context.kwargs["name"])

        manager = model_registry.database_manager
        name = _name()
        with manager.unit_of_work():
            _teams(model_registry).create(name=name)
            assert ran == []
        assert ran == [name]
        with pytest.raises(RuntimeError):
            with manager.unit_of_work():
                _teams(model_registry).create(name=_name())
                raise RuntimeError("roll back")
        assert ran == [name]

    def test_what_a_hook_reads_runs_no_hooks(self, model_registry) -> None:
        ran: List[str] = []

        @hook_db(TeamManager, "list", timing="after")
        def look_again(context: DBHookContext) -> None:
            ran.append(context.method_name)
            _teams(model_registry).list(name="nobody")

        _teams(model_registry).list(name="nobody")
        assert ran == ["list"]

    def test_a_condition_and_the_order_hold(self, model_registry) -> None:
        ran: List[str] = []

        @hook_db(TeamManager, "create", priority=20)
        def second(context: DBHookContext) -> None:
            ran.append("second")

        @hook_db(TeamManager, priority=10)
        def first(context: DBHookContext) -> None:
            if context.method_name == "create":
                ran.append("first")

        @hook_db(TeamManager, "create", condition=lambda context: False)
        def never(context: DBHookContext) -> None:
            ran.append("never")

        _teams(model_registry).create(name=_name())
        assert ran == ["first", "second"]

    def test_what_cannot_be_hooked_is_refused(self) -> None:
        with pytest.raises(ValueError, match="touch"):
            hook_db(TeamManager, "touch")

        async def slow(context: DBHookContext) -> None: ...

        with pytest.raises(TypeError, match="async"):
            hook_db(TeamManager, "create")(slow)


class TestRoutes:
    def test_hooks_run_around_the_request(self) -> None:
        seen: List[Any] = []

        @hook_route(WidgetManager, "create")
        def arriving(context: RouteHookContext) -> None:
            seen.append((context.method_name, context.request.method, context.response))

        @hook_route(WidgetManager, "create", timing="after")
        async def answered(context: RouteHookContext) -> None:
            assert context.response is not None and context.error is None
            context.response.headers["X-Seen"] = "yes"
            seen.append(context.response.status_code)

        client = _client(WidgetManager)
        made = client.post("/v1/widget", json={"widget": {"name": "a"}})
        assert made.status_code == 201, made.text
        assert made.headers["X-Seen"] == "yes"
        assert seen == [("create", "POST", None), 201]
        # Another operation of the same manager runs neither.
        assert client.get("/v1/widget").status_code == 200
        assert len(seen) == 2

    def test_a_before_hook_that_raises_refuses_the_request(self) -> None:
        @hook_route(WidgetManager)
        def closed(context: RouteHookContext) -> None:
            raise HTTPException(status_code=403, detail="closed")

        client = _client(WidgetManager)
        assert client.get("/v1/widget").status_code == 403
        refused = client.post("/v1/widget", json={"widget": {"name": "a"}})
        assert refused.status_code == 403
        assert WidgetManager.rows == {}

    def test_an_after_hook_sees_a_refused_request(self) -> None:
        errors: List[Any] = []

        @hook_route(WidgetManager, "get", timing="after", blocking=True)
        def note(context: RouteHookContext) -> None:
            assert context.response is None
            errors.append(getattr(context.error, "status_code", None))
            raise RuntimeError("the refusal stands")

        assert _client(WidgetManager).get("/v1/widget/none").status_code == 404
        assert errors == [404]

    def test_a_nested_route_belongs_to_the_records_it_serves(self) -> None:
        seen: List[str] = []

        @hook_route(WidgetManager, "list", timing="after")
        def note(context: RouteHookContext) -> None:
            seen.append(context.request.url.path)

        answer = _client(OwnerManager).get("/v1/owner/o1/kid")
        assert answer.status_code == 200, answer.text
        assert seen == ["/v1/owner/o1/kid"]

    def test_only_a_route_can_be_hooked(self) -> None:
        with pytest.raises(ValueError, match="created"):
            hook_route(WidgetManager, "created")

    def test_a_route_of_a_real_app_is_hooked(self, server, admin_a) -> None:
        seen: List[str] = []

        @hook_route(TeamManager, "list", timing="after")
        def note(context: RouteHookContext) -> None:
            seen.append(context.method_name)

        answer = server.get(
            "/v1/team", headers={"Authorization": f"Bearer {admin_a.jwt}"}
        )
        assert answer.status_code == 200, answer.text
        assert seen == ["list"]


class TestOneAppsHooks:
    """The hook tables are the process's; an extension's hooks are not."""

    @pytest.fixture(params=["loaded", "not_loaded"])
    def owner(self, request, model_registry) -> str:
        loaded = sorted(model_registry.loaded_extension_names())
        assert loaded
        return loaded[0] if request.param == "loaded" else "another_apps"

    def _of(self, owner: str, ran: List[str]) -> Callable[[Any], None]:
        """A hook as ``owner``'s module would define it."""

        def note(context: Any) -> None:
            ran.append(context.method_name)

        note.__module__ = f"zephyrex.extensions.{owner}.BLL_Hooks"
        return note

    def test_on_the_database(self, model_registry, owner) -> None:
        ran: List[str] = []
        hook_db(TeamManager, "list")(self._of(owner, ran))
        _teams(model_registry).list(name="nobody")
        assert ran == ([] if owner == "another_apps" else ["list"])

    def test_on_a_route(self, server, admin_a, owner) -> None:
        ran: List[str] = []
        hook_route(TeamManager, "list")(self._of(owner, ran))
        answer = server.get(
            "/v1/team", headers={"Authorization": f"Bearer {admin_a.jwt}"}
        )
        assert answer.status_code == 200, answer.text
        assert ran == ([] if owner == "another_apps" else ["list"])

    def test_on_the_logic_layer(self, model_registry, owner) -> None:
        ran: List[str] = []
        registry = TeamManager._hook_registry
        note = self._of(owner, ran)
        registry.register_hook(TeamManager, "list", "before", note)
        try:
            _teams(model_registry).list(name="nobody")
        finally:
            hooks = registry.hooks["list"]["before"]
            hooks[:] = [hook for hook in hooks if hook["func"] is not note]
            registry._invalidate()
        assert ran == ([] if owner == "another_apps" else ["list"])

    @pytest.mark.parametrize(
        "module, owner",
        [
            ("zephyrex.extensions.payment.BLL_Payment", "payment"),
            ("extensions.payment.BLL_Payment", "payment"),
            ("zephyrex.extensions.MirrorLifecycle", None),
            ("zephyrex.logic.BLL_Auth.user", None),
            ("acme.extensions.payment.hooks", None),
        ],
    )
    def test_whose_a_hook_is(self, module: str, owner: Optional[str]) -> None:
        note = self._of("any", [])
        note.__module__ = module
        assert _owning_extension(note) == owner

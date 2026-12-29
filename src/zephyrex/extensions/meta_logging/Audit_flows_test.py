# SPDX-License-Identifier: AGPL-3.0-or-later
"""What an app's users do reaches the audit log without each flow asking
(SFO #122): changes made through any manager, sign-ins, refused sign-ins and
new accounts."""

import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import HTTPException, Response

from zephyrex.extensions.meta_logging.BLL_Audit_Flows import AUDIT_CHANGES_ENV
from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
    AuditLogManager,
    SystemLogManager,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, UserManager

PASSWORD = "Sturdy-Lantern-42!"


@pytest.fixture(scope="module")
def registries(request, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    """One app with meta_logging and one without, in the same process."""
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    built: Dict[str, Any] = {}
    for name, extensions in (("with", "meta_logging"), ("without", "")):
        directory: Path = tmp_path_factory.mktemp(f"audit_flows_{name}")
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("DATABASE_PATH", str(directory))
            prepare_test_registry()
            built[name] = build_for(
                request,
                db_prefix=f"test.audit_flows.{uuid.uuid4().hex[:8]}",
                extensions=extensions,
            ).state.model_registry
    yield built


@pytest.fixture
def registry(registries: Dict[str, Any]) -> Any:
    return registries["with"]


def _entries(registry: Any, **filters: Any) -> List[Any]:
    manager = AuditLogManager(requester_id=env("ROOT_ID"), model_registry=registry)
    return list(manager.list(**filters))


def _account(registry: Any) -> Any:
    return UserManager.register(
        {"email": f"{uuid.uuid4().hex[:10]}@example.com", "password": PASSWORD},
        registry,
    )


def _login(registry: Any, email: str, password: str) -> Any:
    return UserManager.login(
        {"email": email, "password": password},
        ip_address=f"198.51.100.{uuid.uuid4().int % 250 + 1}",
        model_registry=registry,
        response=Response(),
    )


def test_a_change_is_recorded_with_its_fields_and_never_their_values(
    registry: Any,
) -> None:
    user = _account(registry)
    teams = TeamManager(requester_id=user.id, model_registry=registry)
    team = teams.create(name="Quiet Harbour")
    teams.update(team.id, name="Loud Harbour")
    teams.delete(team.id)

    entries = _entries(registry, resource_id=team.id)
    assert sorted(entry.action for entry in entries) == ["create", "delete", "update"]
    for entry in entries:
        assert entry.user_id == user.id
        assert entry.resource_type == "team"
        assert entry.success is True
        assert "Harbour" not in entry.model_dump_json()
    by_action = {entry.action: entry for entry in entries}
    assert by_action["update"].additional_data["fields"] == ["name"]


def test_an_override_that_calls_its_parent_is_recorded_once(registry: Any) -> None:
    user = _account(registry)

    class Outer(TeamManager):
        def update(self, id: str, **kwargs: Any) -> Any:
            return super().update(id, **kwargs)

    outer = Outer(requester_id=user.id, model_registry=registry)
    team = outer.create(name="Once")
    outer.update(team.id, name="Only once")
    assert len(_entries(registry, resource_id=team.id, action="update")) == 1


def test_writing_the_logs_is_not_itself_recorded(registry: Any) -> None:
    before = len(_entries(registry))
    entry = SystemLogManager(
        requester_id=env("ROOT_ID"), model_registry=registry
    ).create(level="INFO", component="test", message="noted")
    assert _entries(registry, resource_id=entry.id) == []
    assert len(_entries(registry)) == before


def test_recording_changes_can_be_turned_off(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _account(registry)
    monkeypatch.setenv(AUDIT_CHANGES_ENV, "false")
    team = TeamManager(requester_id=user.id, model_registry=registry).create(name="Off")
    assert _entries(registry, resource_id=team.id) == []


def test_sign_up_and_sign_in_are_recorded(registry: Any) -> None:
    user = _account(registry)
    _login(registry, user.email, PASSWORD)
    actions = [e.action for e in _entries(registry, resource_id=user.id)]
    assert actions.count("register") == 1
    assert actions.count("login") == 1


def test_a_refused_sign_in_is_recorded_whether_or_not_it_names_a_user(
    registry: Any,
) -> None:
    user = _account(registry)
    with pytest.raises(HTTPException) as refused:
        _login(registry, user.email, "Wrong-Lantern-42!")
    assert refused.value.status_code == 401
    (entry,) = _entries(registry, resource_id=user.id, action="login_failed")
    assert entry.success is False
    assert entry.ip_address.startswith("198.51.100.")

    unknown = f"{uuid.uuid4().hex}@example.com"
    before = len(_entries(registry, action="login_failed"))
    with pytest.raises(HTTPException):
        _login(registry, unknown, PASSWORD)
    failures = _entries(registry, action="login_failed")
    assert len(failures) == before + 1
    assert all(unknown not in failure.model_dump_json() for failure in failures)


def test_an_app_without_the_extension_is_untouched(registries: Dict[str, Any]) -> None:
    """The hook is on every manager in the process; it acts only for apps
    that loaded meta_logging."""
    before = len(_entries(registries["with"]))
    user = _account(registries["without"])
    TeamManager(requester_id=user.id, model_registry=registries["without"]).create(
        name="Elsewhere"
    )
    assert len(_entries(registries["with"])) == before

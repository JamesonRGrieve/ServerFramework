# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restricted fields (``Field(**Sensitive(...))``) over REST and GraphQL.

The ACL used to be switched off for every real requester: it asked the
requester for a ``has_permission`` method, the framework's User row has none,
and a missing method read as "no policy". Restricted fields were returned to
everyone and could be sorted, filtered and projected on. Now it fails closed:
an ordinary requester holds a restricted field only when the app's grant
source (``set_field_permission_resolver``) grants it; ROOT holds all.

No framework model marks a field restricted, so these tests mark one for their
duration: ``TeamModel.description``, and ``UserModel.last_name`` for an
included object.
"""

from typing import Any, Iterator, List, Tuple

import pytest
from pydantic import BaseModel

from zephyrex.lib.Environment import env
from zephyrex.lib.FieldACL import (
    collect_restricted_fields,
    requires,
    set_field_permission_resolver,
)

TEAM_PERMISSION = "team.description.read"
USER_PERMISSION = "user.last_name.read"


def _classes_named(model_registry: Any, raw: type) -> List[type]:
    bound = [
        model
        for model in getattr(model_registry, "bound_models", ())
        if model.__name__ == raw.__name__
    ]
    return [raw, *bound]


@pytest.fixture
def restricted(server) -> Iterator[None]:
    """Mark Team.description and User.last_name restricted, then restore."""
    from zephyrex.logic.BLL_Auth import TeamModel, UserModel

    registry = server.app.state.model_registry
    saved: List[Tuple[Any, Any]] = []
    for raw, field, permission in (
        (TeamModel, "description", TEAM_PERMISSION),
        (UserModel, "last_name", USER_PERMISSION),
    ):
        for model in _classes_named(registry, raw):
            info = model.model_fields.get(field)
            # Model classes can share one FieldInfo: tag (and save) it once,
            # or the second save records the tag and the restore keeps it.
            if info is None or any(info is done for done, _ in saved):
                continue
            saved.append((info, info.json_schema_extra))
            info.json_schema_extra = {
                **(info.json_schema_extra or {}),  # type: ignore[dict-item]
                **requires(permission),
            }
    collect_restricted_fields.cache_clear()
    try:
        yield
    finally:
        for info, extra in reversed(saved):
            info.json_schema_extra = extra
        collect_restricted_fields.cache_clear()
        set_field_permission_resolver(None)


def _auth(user: Any) -> dict:
    return {"Authorization": f"Bearer {user.jwt}"}


# --- an ordinary requester ------------------------------------------------


def test_a_restricted_field_is_omitted_from_a_record(
    server, admin_a, team_a, restricted
):
    response = server.get(f"/v1/team/{team_a.id}", headers=_auth(admin_a))
    assert response.status_code == 200, response.text
    team = response.json()["team"]
    assert team["name"] == team_a.name
    assert "description" not in team


def test_a_restricted_field_is_omitted_from_a_list(server, admin_a, team_a, restricted):
    response = server.get("/v1/team", headers=_auth(admin_a))
    assert response.status_code == 200, response.text
    teams = response.json()["teams"]
    assert teams and all("description" not in team for team in teams)


@pytest.mark.parametrize(
    "query, context",
    [
        ("sort_by=description", "sort_by"),
        ("description=anything", "filter"),
        ("fields=description", "projection"),
    ],
)
def test_a_restricted_field_cannot_be_queried(
    server, admin_a, team_a, restricted, query, context
):
    response = server.get(f"/v1/team?{query}", headers=_auth(admin_a))
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["context"] == context


def test_an_included_object_is_filtered_too(server, admin_a, team_a, restricted):
    response = server.get("/v1/team?include=created_by_user", headers=_auth(admin_a))
    assert response.status_code == 200, response.text
    included = [
        team["created_by_user"]
        for team in response.json()["teams"]
        if team.get("created_by_user")
    ]
    assert included, response.json()
    for user in included:
        assert user.get("email")
        assert "last_name" not in user


def test_unrestricted_queries_still_work(server, admin_a, team_a, restricted):
    response = server.get("/v1/team?sort_by=name&fields=name", headers=_auth(admin_a))
    assert response.status_code == 200, response.text


# --- a grant source, and ROOT ---------------------------------------------


def test_a_wired_grant_source_grants_the_field(server, admin_a, team_a, restricted):
    set_field_permission_resolver(
        lambda requester, name: requester.id == admin_a.id and name == TEAM_PERMISSION
    )
    record = server.get(f"/v1/team/{team_a.id}", headers=_auth(admin_a))
    assert record.json()["team"]["description"] == team_a.description
    sorted_ = server.get("/v1/team?sort_by=description", headers=_auth(admin_a))
    assert sorted_.status_code == 200, sorted_.text
    # The grant names one permission: the included user's field stays hidden.
    included = server.get("/v1/team?include=created_by_user", headers=_auth(admin_a))
    for team in included.json()["teams"]:
        if team.get("created_by_user"):
            assert "last_name" not in team["created_by_user"]


def test_root_holds_every_restricted_field(server, team_a, restricted):
    from zephyrex.logic.BLL_Auth import TeamManager, TeamModel
    from zephyrex.pydantic2.fastapi import apply_field_acl_to_payload

    manager = TeamManager(
        requester_id=env("ROOT_ID"), model_registry=server.app.state.model_registry
    )
    payload = {"id": team_a.id, "name": team_a.name, "description": "kept"}
    assert apply_field_acl_to_payload(payload, manager, TeamModel) == payload


def test_another_user_is_not_granted_by_someone_elses_grant(
    server, admin_a, admin_b, team_a, team_b, restricted
):
    set_field_permission_resolver(lambda requester, name: requester.id == admin_a.id)
    response = server.get(f"/v1/team/{team_b.id}", headers=_auth(admin_b))
    assert response.status_code == 200, response.text
    assert "description" not in response.json()["team"]


# --- GraphQL ---------------------------------------------------------------


def _graphql(server, user, query: str) -> dict:
    response = server.post("/graphql", json={"query": query}, headers=_auth(user))
    assert response.status_code == 200, response.text
    return response.json()


def test_graphql_omits_a_restricted_field(server, admin_a, team_a, restricted):
    body = _graphql(
        server, admin_a, '{ team(id: "%s") { id name description } }' % team_a.id
    )
    team = (body.get("data") or {}).get("team")
    assert team is not None, body
    assert team["name"] == team_a.name
    assert team.get("description") is None


def test_graphql_returns_a_granted_restricted_field(
    server, admin_a, team_a, restricted
):
    set_field_permission_resolver(lambda requester, name: True)
    body = _graphql(
        server, admin_a, '{ team(id: "%s") { id description } }' % team_a.id
    )
    assert body["data"]["team"]["description"] == team_a.description

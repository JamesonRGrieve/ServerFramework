# SPDX-License-Identifier: AGPL-3.0-or-later
"""``include_deleted`` on the generated read routes, REST and GraphQL.

Every read is live, ROOT's included (SF Data, 29f74904). A ROOT admin client
reaches soft-deleted rows only by asking: ``include_deleted=true`` on
``GET /<resource>``, ``GET /<resource>/{id}`` and ``POST /<resource>/search``,
``includeDeleted: true`` on a model's GraphQL get and list fields. Anyone
else asking is refused (403); not asking reads live, as before."""

import os
import uuid
from typing import Any, Dict

import pytest

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import create_team, create_user

ROOT_ONLY = {"detail": "include_deleted is for ROOT only"}


def _root() -> Dict[str, str]:
    return {"X-API-Key": os.environ["ROOT_API_KEY"]}


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


@pytest.fixture
def tomb(server: Any) -> Dict[str, Any]:
    """A team its creator soft-deleted, a live team of the same creator, and
    a stranger."""
    creator, stranger = create_user(server), create_user(server)
    name = f"tomb {uuid.uuid4().hex[:8]}"
    deleted = create_team(server, creator.id, name=name)
    live = create_team(server, creator.id, name=f"{name} live")
    registry = server.app.state.model_registry
    Team = TeamModel.DB(registry.DB.manager.Base)
    Team.delete(requester_id=creator.id, model_registry=registry, id=deleted.id)
    return {
        "id": deleted.id,
        "live": live.id,
        "name": name,
        "creator": creator,
        "stranger": stranger,
    }


def _listed(server: Any, headers: Dict[str, str], name: str, flag: str = "") -> Any:
    query = f"name__sw={name.replace(' ', '%20')}" + (
        f"&include_deleted={flag}" if flag else ""
    )
    return server.get(f"/v1/team?{query}", headers=headers)


# --- REST list -------------------------------------------------------------


def test_root_lists_the_deleted_row_only_when_it_asks(server, tomb):
    plain = _listed(server, _root(), tomb["name"])
    assert plain.status_code == 200, plain.text
    assert [t["id"] for t in plain.json()["teams"]] == [tomb["live"]]

    asked = _listed(server, _root(), tomb["name"], "true")
    assert asked.status_code == 200, asked.text
    teams = {t["id"]: t for t in asked.json()["teams"]}
    assert set(teams) == {tomb["id"], tomb["live"]}
    assert teams[tomb["id"]]["deleted_at"]
    assert teams[tomb["id"]]["deleted_by_user_id"] == tomb["creator"].id
    assert teams[tomb["live"]]["deleted_at"] is None
    assert teams[tomb["live"]]["deleted_by_user_id"] is None


@pytest.mark.parametrize("who", ["creator", "stranger"])
def test_anyone_else_asking_is_refused(server, tomb, who):
    answer = _listed(server, _bearer(tomb[who]), tomb["name"], "true")
    assert answer.status_code == 403
    assert answer.json() == ROOT_ONLY


def test_false_reads_as_before(server, tomb):
    for flag in ("", "false"):
        answer = _listed(server, _bearer(tomb["creator"]), tomb["name"], flag)
        assert answer.status_code == 200, answer.text
        assert [t["id"] for t in answer.json()["teams"]] == [tomb["live"]]
        assert "deleted_at" not in answer.json()["teams"][0]


# --- REST get ----------------------------------------------------------------


def test_a_deleted_row_is_not_found_without_the_flag(server, tomb):
    """Plain 404 to everyone, ROOT included (SF Data reverted get's 410)."""
    assert server.get(f"/v1/team/{tomb['id']}", headers=_root()).status_code == 404
    stranger = server.get(f"/v1/team/{tomb['id']}", headers=_bearer(tomb["stranger"]))
    assert stranger.status_code == 404


def test_root_asking_gets_the_tombstone(server, tomb):
    answer = server.get(f"/v1/team/{tomb['id']}?include_deleted=true", headers=_root())
    assert answer.status_code == 200, answer.text
    team = answer.json()["team"]
    assert team["id"] == tomb["id"]
    assert team["deleted_at"]
    assert team["deleted_by_user_id"] == tomb["creator"].id


def test_a_stranger_asking_for_the_tombstone_is_refused(server, tomb):
    answer = server.get(
        f"/v1/team/{tomb['id']}?include_deleted=true",
        headers=_bearer(tomb["stranger"]),
    )
    assert answer.status_code == 403
    assert answer.json() == ROOT_ONLY


# --- REST search -------------------------------------------------------------


def _searched(server: Any, headers: Dict[str, str], name: str, flag: str = "") -> Any:
    return server.post(
        "/v1/team/search" + (f"?include_deleted={flag}" if flag else ""),
        json={"team": {"name": {"sw": name}}},
        headers=headers,
    )


def test_root_searches_the_deleted_row_only_when_it_asks(server, tomb):
    plain = _searched(server, _root(), tomb["name"])
    assert plain.status_code == 200, plain.text
    assert [t["id"] for t in plain.json()["teams"]] == [tomb["live"]]
    asked = _searched(server, _root(), tomb["name"], "true")
    assert asked.status_code == 200, asked.text
    assert {t["id"] for t in asked.json()["teams"]} == {tomb["id"], tomb["live"]}
    refused = _searched(server, _bearer(tomb["stranger"]), tomb["name"], "true")
    assert refused.status_code == 403
    assert refused.json() == ROOT_ONLY


# --- the contract ------------------------------------------------------------


def test_openapi_documents_the_parameter(server):
    paths = server.get("/openapi.json").json()["paths"]
    for path, method in (
        ("/v1/team", "get"),
        ("/v1/team/{id}", "get"),
        ("/v1/team/search", "post"),
    ):
        params = {p["name"]: p for p in paths[path][method].get("parameters", [])}
        assert "include_deleted" in params, (path, method)
        assert params["include_deleted"]["in"] == "query"
        assert params["include_deleted"]["schema"].get("default") is False


def test_the_sdk_sends_the_parameter():
    from zephyrex.sdk.AbstractSDKHandler import ResourceConfig, ResourceManager

    sent = []

    class Handler:
        logger = None

        def _request(self, method, endpoint, query_params=None, **kwargs):
            sent.append((method, endpoint, query_params))
            return {}

    teams = ResourceManager(
        Handler(),  # type: ignore[arg-type]
        ResourceConfig(name="team", name_plural="teams", endpoint="/v1/team"),
    )
    teams.get("t1", include_deleted=True)
    teams.list(include_deleted=True)
    teams.get("t1")
    assert sent[0] == ("GET", "/v1/team/t1", {"include_deleted": "true"})
    assert sent[1][2]["include_deleted"] == "true"
    assert sent[2] == ("GET", "/v1/team/t1", None)


# --- GraphQL -----------------------------------------------------------------


def _gql(server: Any, headers: Dict[str, str], query: str) -> Dict[str, Any]:
    answer = server.post("/graphql", json={"query": query}, headers=headers)
    assert answer.status_code == 200, answer.text
    body: Dict[str, Any] = answer.json()
    return body


def _all_team_ids(server: Any, flag: str) -> set:
    """Every team ROOT's GraphQL list returns, page by page (the field
    takes no filter, and the session's teams outnumber one page)."""
    seen: set = set()
    for page in range(200):
        query = f"{{ teams(limit: 100, offset: {page * 100}{flag}) {{ id }} }}"
        teams = _gql(server, _root(), query)["data"]["teams"]
        seen.update(t["id"] for t in teams)
        if len(teams) < 100:
            break
    return seen


def test_graphql_root_lists_the_deleted_row_only_when_it_asks(server, tomb):
    plain = _all_team_ids(server, "")
    assert tomb["live"] in plain and tomb["id"] not in plain
    asked = _all_team_ids(server, ", includeDeleted: true")
    assert {tomb["id"], tomb["live"]} <= asked


@pytest.mark.parametrize(
    "field", ["teams(includeDeleted: true)", 'team(id: "{id}", includeDeleted: true)']
)
def test_graphql_anyone_else_asking_is_refused(server, tomb, field):
    query = "{ " + field.replace("{id}", tomb["id"]) + " { id } }"
    body = _gql(server, _bearer(tomb["stranger"]), query)
    assert body.get("data") in (None, {}) or not any(body["data"].values())
    error = body["errors"][0]
    assert error["message"] == ROOT_ONLY["detail"]
    assert error["extensions"]["code"] == "FORBIDDEN"


def test_graphql_a_deleted_row_is_not_found_without_the_flag(server, tomb):
    query = f'{{ team(id: "{tomb["id"]}") {{ id }} }}'
    assert _gql(server, _root(), query)["errors"][0]["message"].startswith("404")
    stranger = _gql(server, _bearer(tomb["stranger"]), query)
    assert stranger["errors"][0]["message"].startswith("404")
    asked = _gql(
        server,
        _root(),
        f'{{ team(id: "{tomb["id"]}", includeDeleted: true) {{ id }} }}',
    )
    assert asked["data"]["team"]["id"] == tomb["id"]


def test_graphql_introspection_shows_the_argument_but_grants_nothing(server, tomb):
    """A client generated from introspection sees ``includeDeleted`` on the
    read fields, and still reads nothing more by sending it: the argument
    widens no one but ROOT."""
    schema = _gql(
        server,
        _bearer(tomb["stranger"]),
        '{ __type(name: "Query") { fields { name args { name type { name } } } } }',
    )
    fields = {f["name"]: f for f in schema["data"]["__type"]["fields"]}
    for name in ("team", "teams"):
        args = {a["name"]: a for a in fields[name]["args"]}
        assert "includeDeleted" in args, name
    refused = _gql(
        server, _bearer(tomb["stranger"]), "{ teams(includeDeleted: false) { id } }"
    )
    assert "errors" not in refused
    assert tomb["id"] not in {t["id"] for t in refused["data"]["teams"]}


def test_root_id_is_root(server):
    """The ROOT this file's requests run as is the ROOT_ID principal."""
    from zephyrex.lib.InboundSecurity import resolve_principal_from_api_key

    assert resolve_principal_from_api_key(os.environ["ROOT_API_KEY"]) == env("ROOT_ID")

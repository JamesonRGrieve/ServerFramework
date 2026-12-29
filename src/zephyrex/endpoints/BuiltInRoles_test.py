# SPDX-License-Identifier: AGPL-3.0-or-later
"""The built-in roles are public, over REST and GraphQL (ServerFrameworkOld
#123): a client's forms need their ids, which are a server's settings."""

from typing import Any

from zephyrex.lib.Environment import env
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)

BUILT_IN = "/v1/role/public/built-in"


def test_anyone_reads_the_built_in_roles(server):
    server.cookies.clear()
    response = server.get(BUILT_IN)
    assert response.status_code == 200, response.text
    roles = {role["name"]: role for role in response.json()["roles"]}
    assert {name: role["id"] for name, role in roles.items()} == {
        "user": env("USER_ROLE_ID"),
        "admin": env("ADMIN_ROLE_ID"),
        "superadmin": env("SUPERADMIN_ROLE_ID"),
    }
    assert roles["admin"]["parent_id"] == env("USER_ROLE_ID")
    assert set(roles["user"]) == {"id", "name", "friendly_name", "parent_id"}


def test_and_over_graphql(server):
    server.cookies.clear()
    response = server.post(
        "/graphql", json={"query": "{ roleBuiltIn { roles { id name parentId } } }"}
    )
    assert response.status_code == 200, response.text
    assert "errors" not in response.json(), response.text
    names = [r["name"] for r in response.json()["data"]["roleBuiltIn"]["roles"]]
    assert names == ["user", "admin", "superadmin"]


def test_the_rest_of_the_roles_still_need_a_sign_in(server):
    server.cookies.clear()
    assert server.get("/v1/role").status_code == 401
    assert server.get(f"/v1/role/{env('USER_ROLE_ID')}").status_code == 401


def _probe_built_in(context: ProbeContext) -> Any:
    return context.server.get(BUILT_IN, headers=context.headers)


QUERY_PROBES = {"RoleManager.built_in_route": _probe_built_in}


def test_it_reads_no_rows_however_many_roles(server):
    routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
    assert {route.key for route in routes} == set(QUERY_PROBES)
    registry = server.app.state.model_registry
    metadata = registry.database_manager.Base.metadata
    assert_probes_flat(
        routes,
        QUERY_PROBES,
        ProbeContext(server=server, user=None, team=None, entity=None, headers={}),
        registry.database_manager.engine,
        [table for table in metadata.sorted_tables if table.name == "roles"],
    )

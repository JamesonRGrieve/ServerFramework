# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user sees the teams they belong to, never everyone's.

ServerFrameworkOld#270: a newly registered user's team list showed every
team. Teams are not team-scoped rows (``team_scoped = False`` on their
endpoint tests), so AbstractEPTest's cross-tenant list check skips them;
this is that check for teams, on the REST list and the GraphQL list.
"""

from typing import Any, Dict

from zephyrex.testing.factories import create_user


def _bearer(jwt: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {jwt}"}


def _listed(server: Any, jwt: str) -> str:
    rest = server.get("/v1/team", headers=_bearer(jwt))
    assert rest.status_code == 200, rest.text
    graphql = server.post(
        "/graphql", json={"query": "{ teams { id name } }"}, headers=_bearer(jwt)
    )
    assert graphql.status_code == 200, graphql.text
    assert not graphql.json().get("errors"), graphql.json()
    return str(rest.text) + str(graphql.text)


def test_a_new_user_lists_none_of_other_users_teams(
    server: Any, admin_a: Any, admin_b: Any, team_a: Any, team_b: Any
) -> None:
    newcomer = create_user(server)
    seen = _listed(server, newcomer.jwt)
    assert str(team_a.id) not in seen
    assert str(team_b.id) not in seen


def test_a_member_lists_their_own_team_and_not_anothers(
    server: Any, admin_a: Any, admin_b: Any, team_a: Any, team_b: Any
) -> None:
    seen = _listed(server, admin_a.jwt)
    assert str(team_a.id) in seen
    assert str(team_b.id) not in seen

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's credential (password hash and salt) is never an API resource.

UserCredentialManager set no ``routes_to_register``, so it was served the
full default CRUD on REST (``/v1/user_credential``) and, following that
list, on GraphQL: a signed-in user read their own ``password_hash`` and
``password_salt`` (SF HTTP's probe sf-http-09b). A password is set and
changed through the user routes; the manager is used only in-process.

The two cross-user tests (another user's password set through POST, other
users' rows in the list) also say, run before the fix, how far the exposure
on a deployed app went."""

import base64
import uuid
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.lib.Environment import env
from zephyrex.testing.factories import TEST_PASSWORD, create_user

ROUTE = "/v1/user_credential"
# The secret columns no GraphQL type reads (camelCase), from the sweep: each
# is write-only on its model (Secret_fields_test), so no type carries it.
SECRET_GRAPHQL_NAMES = frozenset(
    {
        "passwordHash",
        "passwordSalt",
        "codeHash",
        "codeSalt",
        "codeFingerprint",
        "tokenHash",
        "binding",
        "bindingHash",
        "stateHash",
        "browserKeyHash",
        "secret",
    }
)
# Fields that share a secret column's name but carry no secret: whether a
# provider setting is secret (a bool, never its value).
NOT_SECRETS = frozenset({("RootProviderSettingType", "secret")})
OTHER_PASSWORD = "an-attacker-chose-this-1"


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _root() -> Dict[str, str]:
    return {"X-API-Key": env("ROOT_API_KEY")}


def _signs_in(server: Any, email: str, password: str) -> bool:
    basic = base64.b64encode(f"{email}:{password}".encode()).decode()
    response = server.post(
        "/v1/user/authorize", headers={"Authorization": f"Basic {basic}"}
    )
    return response.status_code == 200 and "token" in response.json()


def _callers(server: Any) -> Iterator[Any]:
    yield "user", _bearer(create_user(server))
    yield "root", _root()


@pytest.mark.security
def test_the_credential_routes_are_not_served(server):
    """GET, list, POST, PUT, PATCH and DELETE on /v1/user_credential are not
    served to a user or to ROOT."""
    any_id = str(uuid.uuid4())
    for who, headers in _callers(server):
        answers = {
            "list": server.get(ROUTE, headers=headers),
            "search": server.post(f"{ROUTE}/search", json={}, headers=headers),
            "get": server.get(f"{ROUTE}/{any_id}", headers=headers),
            "create": server.post(
                ROUTE,
                json={"user_credential": {"password": OTHER_PASSWORD}},
                headers=headers,
            ),
        }
        for name, response in answers.items():
            assert response.status_code == 404, (who, name, response.text[:200])
        for method in ("put", "patch", "delete"):
            response = server.request(
                method.upper(), f"{ROUTE}/{any_id}", json={}, headers=headers
            )
            assert response.status_code in (404, 405), (who, method)


@pytest.mark.security
def test_a_user_reads_no_password_hash_over_rest(server):
    """Before the fix the list answered the caller's own rows, hash and salt
    included."""
    user = create_user(server)
    response = server.get(ROUTE, headers=_bearer(user))
    assert "password_hash" not in response.text
    assert "password_salt" not in response.text


@pytest.mark.security
def test_another_user_s_password_cannot_be_set_through_post(server):
    """A credential POSTed with another user's user_id must not become that
    user's password."""
    attacker, victim = create_user(server), create_user(server)
    server.post(
        ROUTE,
        json={"user_credential": {"user_id": victim.id, "password": OTHER_PASSWORD}},
        headers=_bearer(attacker),
    )
    assert not _signs_in(server, victim.email, OTHER_PASSWORD)
    assert _signs_in(server, victim.email, TEST_PASSWORD)


@pytest.mark.security
def test_the_list_shows_no_other_user_s_credential(server):
    reader, other = create_user(server), create_user(server)
    response = server.get(ROUTE, headers=_bearer(reader))
    assert other.id not in response.text


def _schema(server: Any, headers: Dict[str, str]) -> Dict[str, Any]:
    response = server.post(
        "/graphql",
        json={
            "query": "{ __schema { queryType { fields { name } } "
            "mutationType { fields { name } } "
            "types { name fields { name } inputFields { name } } } }"
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text[:300]
    schema: Dict[str, Any] = response.json()["data"]["__schema"]
    return schema


@pytest.mark.security
def test_graphql_has_no_credential_field_and_no_type_carries_the_hash(server):
    for who, headers in _callers(server):
        schema = _schema(server, headers)
        operations: List[str] = [
            field["name"]
            for root in ("queryType", "mutationType")
            for field in ((schema.get(root) or {}).get("fields") or [])
        ]
        assert not [n for n in operations if "credential" in n.lower()], who
        exposed = [
            f"{kind['name']}.{field['name']}"
            for kind in schema["types"]
            if not kind["name"].endswith("Input")  # writes, not reads
            for field in (kind.get("fields") or [])
            if field["name"] in SECRET_GRAPHQL_NAMES
            and (kind["name"], field["name"]) not in NOT_SECRETS
        ]
        filters = [
            f"{kind['name']}.{field['name']}"
            for kind in schema["types"]
            if kind["name"].endswith("FilterInput")
            for field in (kind.get("inputFields") or [])
            if any(field["name"].startswith(name) for name in SECRET_GRAPHQL_NAMES)
        ]
        assert filters == [], (who, filters)
        assert exposed == [], (who, exposed)


@pytest.mark.security
def test_graphql_cannot_read_a_credential(server):
    user = create_user(server)
    response = server.post(
        "/graphql",
        json={"query": "{ userCredentials { id passwordHash passwordSalt } }"},
        headers=_bearer(user),
    )
    assert "passwordHash" not in response.text or "errors" in response.json()
    data = (response.json().get("data") or {}) if response.status_code == 200 else {}
    assert not data.get("userCredentials")


@pytest.mark.security
def test_graphql_cannot_reach_a_credential_through_its_user(server):
    """The user type listed its credentials (reverse navigation), whatever
    the credential manager serves."""
    user = create_user(server)
    response = server.post(
        "/graphql",
        json={
            "query": '{ user(id: "%s") { id userCredentials { passwordHash } } }'
            % user.id
        },
        headers=_bearer(user),
    )
    body = response.json() if response.status_code == 200 else {}
    assert body.get("errors"), response.text[:300]
    assert "$2" not in response.text  # no bcrypt hash in the answer


@pytest.mark.security
def test_a_password_is_still_set_in_process(server):
    """The manager stays usable in-process (CLI, SCIM, LDAP, erasure)."""
    from zephyrex.logic.BLL_Auth import UserCredentialManager

    user = create_user(server)

    UserCredentialManager(
        requester_id=user.id, model_registry=server.app.state.model_registry
    ).create(user_id=user.id, password=OTHER_PASSWORD)
    assert _signs_in(server, user.email, OTHER_PASSWORD)

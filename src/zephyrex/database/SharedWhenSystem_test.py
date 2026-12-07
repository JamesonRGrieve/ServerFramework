# SPDX-License-Identifier: AGPL-3.0-or-later
"""A row SYSTEM wrote is every user's to view only on a model that shares
them (``shared_when_system``): the seeded catalogs. Anywhere else (a team
SCIM provisioned, a row created with the SYSTEM API key) it is seen by its
owner, its team and its grants, like any row."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List

import pytest

from zephyrex.database.StaticPermissions import shared_when_system
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import add_user_to_team, create_user

#: Columns that make a row someone's: a model with one is never a catalog.
OWNER_COLUMNS = ("user_id", "team_id")


def _system_team(model_registry: Any) -> Dict[str, Any]:
    """A team written as SCIM provisioning writes one
    (BLL_SCIMConsumer.create_group): as SYSTEM, through the database class."""
    team: Dict[str, Any] = TeamModel.DB(model_registry.DB.manager.Base).create(
        requester_id=env("SYSTEM_ID"),
        model_registry=model_registry,
        return_type="dict",
        name=f"tenant-{uuid.uuid4().hex[:8]}",
    )
    return team


def _sees(server: Any, user: Any, team: Dict[str, Any]) -> Dict[str, bool]:
    headers = {"Authorization": f"Bearer {user.jwt}"}
    listed = server.get("/v1/team", headers=headers)
    assert listed.status_code == 200, listed.text
    got = server.get(f"/v1/team/{team['id']}", headers=headers)
    graphql = server.post(
        "/graphql", json={"query": "{ teams { id name } }"}, headers=headers
    )
    assert graphql.status_code == 200, graphql.text
    assert not graphql.json().get("errors"), graphql.json()
    return {
        "rest_list": team["name"] in listed.text,
        "rest_get": got.status_code == 200 and team["name"] in got.text,
        "graphql_list": team["name"] in graphql.text,
    }


def test_a_team_system_provisioned_is_its_members_not_everyones(
    server: Any, model_registry: Any
) -> None:
    member, outsider = create_user(server), create_user(server)
    team = _system_team(model_registry)
    add_user_to_team(server, member.id, team["id"], env("USER_ROLE_ID"))

    assert _sees(server, member, team) == dict.fromkeys(
        ("rest_list", "rest_get", "graphql_list"), True
    )
    assert _sees(server, outsider, team) == dict.fromkeys(
        ("rest_list", "rest_get", "graphql_list"), False
    )


def test_a_row_made_with_the_system_api_key_is_not_an_outsiders(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API-key channel: a create made with SYSTEM_API_KEY on a model that
    does not share SYSTEM rows (teams) is not readable by another user."""
    # SYSTEM_API_KEY has no default: a deployment that configures it opens
    # this channel, so the test configures it.
    system_key = f"system-{uuid.uuid4().hex}"
    monkeypatch.setenv("SYSTEM_API_KEY", system_key)
    outsider = create_user(server)
    name = f"keyed-{uuid.uuid4().hex[:8]}"
    created = server.post(
        "/v1/team",
        json={"team": {"name": name, "description": "made with the SYSTEM key"}},
        # A JWT route takes the key as its bearer token (UserManager.auth
        # resolves a configured key to its principal).
        headers={"Authorization": f"Bearer {system_key}"},
    )
    assert created.status_code < 300, created.text
    team = created.json()["team"]
    assert str(team["created_by_user_id"]) == str(env("SYSTEM_ID"))

    assert _sees(server, outsider, team) == dict.fromkeys(
        ("rest_list", "rest_get", "graphql_list"), False
    )


def _shared_models(model_registry: Any) -> List[Any]:
    base = model_registry.DB.manager.Base
    shared = []
    for relationship in model_registry.model_relationships:
        model = relationship[0] if relationship else None
        if model is None:
            continue
        try:
            db_cls = model.DB(base)
        except Exception:  # noqa: BLE001 - a table-less model shares nothing
            continue
        if shared_when_system(db_cls):
            shared.append(db_cls)
    return shared


def test_a_model_that_shares_system_rows_has_no_owner(model_registry: Any) -> None:
    """A per-owner model cannot be opted in by mistake: a model whose rows
    belong to a user or a team never shares the ones SYSTEM wrote."""
    shared = _shared_models(model_registry)
    assert shared, "no model shares SYSTEM rows: the catalogs lost their flag"
    owned = {
        db_cls.__tablename__: [c for c in OWNER_COLUMNS if hasattr(db_cls, c)]
        for db_cls in shared
    }
    assert {table: cols for table, cols in owned.items() if cols} == {}


@pytest.mark.parametrize(
    "model_path",
    [
        "zephyrex.logic.BLL_Extensions.ExtensionModel",
        "zephyrex.logic.BLL_Extensions.AbilityModel",
        "zephyrex.logic.BLL_Providers.ProviderModel",
        "zephyrex.logic.BLL_Providers.ProviderExtensionModel",
        "zephyrex.logic.BLL_Providers.ProviderExtensionAbilityModel",
        "zephyrex.logic.BLL_Auth.rate_limit.RateLimitPolicyModel",
        "zephyrex.extensions.auth_privacy.BLL_Auth_Privacy.DataRegionModel",
    ],
)
def test_the_seeded_catalogs_share_system_rows(model_path: str) -> None:
    import importlib

    module, name = model_path.rsplit(".", 1)
    assert getattr(importlib.import_module(module), name).shared_when_system is True


@pytest.mark.parametrize(
    "model_path",
    [
        "zephyrex.extensions.saml_consumer.BLL_SAMLConsumer.SamlIdentityProviderModel",
        "zephyrex.extensions.ldap_consumer.BLL_LDAPConsumer.LdapDirectoryModel",
        "zephyrex.extensions.ldap_provider.BLL_LDAPProvider.LdapServiceAccountModel",
        "zephyrex.extensions.x509_consumer.BLL_X509Consumer.X509TrustAnchorModel",
        "zephyrex.extensions.forward_auth_provider.BLL_ForwardAuthProvider.ForwardAuthRuleModel",
    ],
)
def test_the_sign_in_configuration_is_not_shared(model_path: str) -> None:
    """Directory bind accounts, trust anchors, identity providers and
    forward-auth rules are the operator's: SYSTEM writing them does not make
    them every user's (their flows read them as ROOT)."""
    import importlib

    module, name = model_path.rsplit(".", 1)
    model = getattr(importlib.import_module(module), name)
    assert getattr(model, "shared_when_system", False) is False

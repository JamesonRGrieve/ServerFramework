# SPDX-License-Identifier: AGPL-3.0-or-later
"""The generated SDKs (Python, TypeScript, Rust) name each resource as the
server does. They derived the name with ``stringcase`` (``APIKeyManager`` ->
``a_p_i_key``) and the plural with a plain ``inflect`` engine, while the
server's routes use ``manager_resource_name`` and ``plural_noun``
(classical, with declared invariants): wherever the two differed, the SDK
called the wrong path and posted batches under the wrong envelope key."""

from __future__ import annotations

import pytest

from zephyrex.lib.Environment import plural_noun
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.util import manager_resource_name
from zephyrex.sdk.SDKGenerator import generate_sdk_handler_for
from zephyrex.sdk.SDKModel import BodyField, extract_resources, resolve_body_key


class APIKeyManager(RouterMixin):
    pass


class OAuthClientManager(RouterMixin):
    pass


class UserMetadataManager(RouterMixin):
    pass


class TeamMetadataManager(RouterMixin):
    pass


class PersonaManager(RouterMixin):
    pass


class IndexManager(RouterMixin):
    pass


class CriterionManager(RouterMixin):
    pass


class EntityStatusManager(RouterMixin):
    pass


class WidgetManager(RouterMixin):
    pass


MANAGERS = [
    APIKeyManager,
    OAuthClientManager,
    UserMetadataManager,
    TeamMetadataManager,
    PersonaManager,
    IndexManager,
    CriterionManager,
    EntityStatusManager,
    WidgetManager,
]


@pytest.mark.parametrize("manager", MANAGERS, ids=lambda m: m.__name__)
def test_the_sdk_names_each_resource_as_the_server_does(manager):
    server_name = manager_resource_name(manager)
    (resource,) = extract_resources([manager])
    assert resource.name == server_name
    assert resource.name_plural == plural_noun(server_name)
    assert resource.endpoint == f"/v1/{server_name}"


@pytest.mark.parametrize("manager", MANAGERS, ids=lambda m: m.__name__)
def test_batch_envelopes_use_the_server_plural(manager):
    (resource,) = extract_resources([manager])
    key = resolve_body_key(BodyField("name_plural", "items"), resource)
    assert key == plural_noun(manager_resource_name(manager))


@pytest.mark.parametrize("manager", MANAGERS, ids=lambda m: m.__name__)
def test_the_python_handler_carries_the_server_names(manager):
    server_name = manager_resource_name(manager)
    source = generate_sdk_handler_for(manager)
    assert f'name="{server_name}"' in source
    assert f'name_plural="{plural_noun(server_name)}"' in source


@pytest.mark.parametrize(
    "manager, name, plural",
    [
        (APIKeyManager, "api_key", "api_keys"),
        (OAuthClientManager, "o_auth_client", "o_auth_clients"),
        (UserMetadataManager, "user_metadata", "user_metadata"),
        (TeamMetadataManager, "team_metadata", "team_metadata"),
        (EntityStatusManager, "entity_status", "entity_statuses"),
        (WidgetManager, "widget", "widgets"),
    ],
)
def test_pinned_names(manager, name, plural):
    (resource,) = extract_resources([manager])
    assert (resource.name, resource.name_plural) == (name, plural)


def test_leading_underscores_are_still_dropped():
    class _GenTestHiddenManager(RouterMixin):
        prefix = "/v1/hidden"

    (resource,) = extract_resources([_GenTestHiddenManager])
    assert resource.name == "gen_test_hidden"

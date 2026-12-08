# SPDX-License-Identifier: AGPL-3.0-or-later
"""A local MCP server is the operator's: only a root- or system-scoped
instance may start one.

The commands in ``MCP_STDIO_SERVERS_FILE`` are the operator's, but any user
could add a user-scoped ``mcp_stdio`` instance naming one of them (the scope
guard refused only the root and system scopes to users) and then start that
command and call its tools as themselves: a filesystem server on the
operator's documents, say. A provider marked ``operator_scopes_only`` now
takes instances in the root and system scopes only, whoever asks, and a
user- or team-scoped row made before that never starts its command."""

import sys
import uuid
from typing import Any, Iterator

import pytest
from fastapi import HTTPException

from zephyrex.extensions.conftest import extension_app_lifetime
from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.extensions.mcp_client.PRV_Stdio import (
    SERVERS_FILE_ENV,
    PRV_Stdio_MCPClient,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
)
from zephyrex.testing.factories import provider_instance_as


@pytest.fixture(scope="module")
def extension_app(request: pytest.FixtureRequest) -> Iterator[Any]:
    """With the auth companions: users make instances here."""
    yield from extension_app_lifetime(request, with_companions=True)


@pytest.fixture
def registry(extension_app: Any) -> Any:
    return extension_app.state.model_registry


@pytest.fixture
def user(registry: Any) -> str:
    email = f"stdio-{uuid.uuid4().hex}@example.com"
    made: Any = UserModel.DB(registry.DB.manager.Base).create(
        requester_id=env("SYSTEM_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=UserModel,
        email=email,
        username=email.split("@")[0],
        first_name="Test",
        last_name="User",
        display_name="Test User",
    )
    return str(made.id)


@pytest.fixture
def marker(tmp_path, set_env) -> Any:
    """A servers file whose one server, ``touch``, leaves ``marker`` behind
    if it is ever started."""
    made = tmp_path / "started"
    declared = tmp_path / "mcp.json"
    declared.write_text(
        '{"mcpServers": {"touch": {"command": "%s", "args": ["-c", '
        '"import pathlib; pathlib.Path(%r).touch()"]}}}' % (sys.executable, str(made))
    )
    set_env(SERVERS_FILE_ENV, str(declared))
    return made


def test_the_provider_is_marked():
    assert PRV_Stdio_MCPClient.operator_scopes_only is True


@pytest.mark.parametrize("scope", ["user", "team"])
def test_a_user_cannot_add_one(registry, user, scope):
    with pytest.raises(HTTPException) as refused:
        provider_instance_as(
            registry,
            PRV_Stdio_MCPClient.name,
            {"server": "touch"},
            requester_id=user,
            scope=scope,
        )
    assert refused.value.status_code == 403


def test_not_even_root_makes_a_user_scoped_one(registry):
    with pytest.raises(HTTPException) as refused:
        provider_instance_as(
            registry, PRV_Stdio_MCPClient.name, {"server": "touch"}, scope="user"
        )
    assert refused.value.status_code == 403


def test_one_is_never_moved_out_of_the_operators_scopes(registry):
    instance = provider_instance_as(
        registry, PRV_Stdio_MCPClient.name, {"server": "touch"}, scope="system"
    )
    instances = ProviderInstanceManager(
        model_registry=registry, requester_id=env("ROOT_ID")
    )
    with pytest.raises(HTTPException) as refused:
        instances.update(instance.id, scope="user")
    assert refused.value.status_code == 403
    assert instances.get(id=instance.id).scope == "system"


async def test_an_existing_user_scoped_row_never_starts_its_command(
    registry, user, marker
):
    # A row made before the rule, written past the manager.
    provider = ProviderManager(
        model_registry=registry, requester_id=env("ROOT_ID")
    ).get(name=PRV_Stdio_MCPClient.name)
    row: Any = ProviderInstanceModel.DB(registry.DB.manager.Base).create(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=ProviderInstanceModel,
        name=f"stdio_{uuid.uuid4().hex}",
        provider_id=provider.id,
        scope="user",
        user_id=user,
    )
    instance = ProviderInstanceModel.model_validate(row, from_attributes=True)
    with pytest.raises(PermanentExternalError, match="operator"):
        PRV_Stdio_MCPClient.parameters(instance)
    with pytest.raises(PermanentExternalError, match="operator"):
        await PRV_Stdio_MCPClient.tools(instance)
    assert not marker.exists()

# SPDX-License-Identifier: AGPL-3.0-or-later
"""The server's own disk is the operator's: only a root- or system-scoped
``local_disk`` instance may use it.

Any user could add a user-scoped ``local_disk`` instance naming a directory
(the scope guard refused only the root and system scopes to users) and then
read and write anywhere the server process can: its configuration, its
keys, another user's files. A user- or team-scoped instance is now refused
when it is made, and a row made before that is refused where it is used,
touching nothing."""

import uuid
from typing import Any, Iterator

import pytest
from fastapi import HTTPException

from zephyrex.extensions.cloud.PRV_LocalDisk import PRV_LocalDisk_Cloud
from zephyrex.extensions.conftest import extension_app_lifetime
from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.BLL_Providers import ProviderInstanceModel, ProviderManager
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
    email = f"disk-{uuid.uuid4().hex}@example.com"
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


def test_the_provider_is_marked():
    assert PRV_LocalDisk_Cloud.operator_scopes_only is True


@pytest.mark.parametrize("scope", ["user", "team"])
def test_a_user_cannot_add_one(registry, user, scope, tmp_path):
    with pytest.raises(HTTPException) as refused:
        provider_instance_as(
            registry,
            PRV_LocalDisk_Cloud.name,
            {"directory": str(tmp_path)},
            requester_id=user,
            scope=scope,
        )
    assert refused.value.status_code == 403


async def test_an_existing_user_scoped_row_touches_nothing(
    registry, user, tmp_path, monkeypatch
):
    # A row made before the rule, written past the manager.
    provider = ProviderManager(
        model_registry=registry, requester_id=env("ROOT_ID")
    ).get(name=PRV_LocalDisk_Cloud.name)
    row: Any = ProviderInstanceModel.DB(registry.DB.manager.Base).create(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=ProviderInstanceModel,
        name=f"disk_{uuid.uuid4().hex}",
        provider_id=provider.id,
        scope="user",
        user_id=user,
    )
    instance = ProviderInstanceModel.model_validate(row, from_attributes=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("the operator's")
    # Its directory names the operator's files.
    monkeypatch.setattr(
        PRV_LocalDisk_Cloud,
        "setting",
        classmethod(
            lambda cls, row, key: str(tmp_path) if key == "directory" else None
        ),
    )
    with pytest.raises(PermanentExternalError, match="operator"):
        await PRV_LocalDisk_Cloud.download(instance, "secret.txt")
    with pytest.raises(PermanentExternalError, match="operator"):
        await PRV_LocalDisk_Cloud.upload(instance, "planted.txt", b"x")
    assert not (tmp_path / "planted.txt").exists()


async def test_the_operators_instance_still_works(provider_instance, tmp_path):
    instance = provider_instance(
        PRV_LocalDisk_Cloud, settings={"directory": str(tmp_path / "store")}
    )
    await PRV_LocalDisk_Cloud.upload(instance, "a.txt", b"x")
    assert await PRV_LocalDisk_Cloud.download(instance, "a.txt") == b"x"

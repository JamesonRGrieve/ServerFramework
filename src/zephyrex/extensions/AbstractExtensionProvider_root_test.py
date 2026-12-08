# SPDX-License-Identifier: AGPL-3.0-or-later
"""AbstractStaticExtension.root against a booted, seeded app."""

import pytest

from zephyrex.extensions.email.EXT_EMail import EXT_EMail
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import RotationManager, root_rotation_name
from zephyrex.pydantic2.registry import ModelRegistry


@pytest.fixture
def email_registry(isolated_extension_server):
    """A freshly built app with the email extension (which ships providers, so
    its root rotation is seeded); building it attaches its registry."""
    isolated_extension_server("email")
    EXT_EMail._root_rotation_cache = None
    registry = ModelRegistry.attached()
    assert registry is not None
    yield registry
    EXT_EMail._root_rotation_cache = None


@pytest.mark.parametrize(
    "extension_name, expected",
    [
        ("email", "Root_Email"),
        ("auth_mfa", "Root_Auth_Mfa"),
        ("database_memory", "Root_Database_Memory"),
    ],
)
def test_root_rotation_name(extension_name, expected):
    assert root_rotation_name(extension_name) == expected


def test_root_targets_the_seeded_root_rotation(email_registry):
    root = EXT_EMail.root

    assert root is not None
    seeded = RotationManager(
        model_registry=email_registry, requester_id=env("ROOT_ID")
    ).get(name=root_rotation_name(EXT_EMail.name))
    assert root.target_id == seeded.id
    assert root.model_registry is email_registry


def test_root_is_cached_per_registry(email_registry):
    first = EXT_EMail.root
    assert first is not None
    assert EXT_EMail.root is first


def test_root_is_rebuilt_when_a_different_registry_is_attached(email_registry):
    stale = RotationManager(model_registry=email_registry, requester_id=env("ROOT_ID"))
    stale.model_registry = object()
    EXT_EMail._root_rotation_cache = stale

    root = EXT_EMail.root

    assert root is not None and root is not stale
    assert root.model_registry is email_registry


@pytest.fixture
def configured_email_registry(isolated_extension_server, monkeypatch):
    """An email app whose SendGrid provider is the only one configured, so
    the seeders link its root instance, and only it, into Root_Email.

    The seeder links every provider with any of its variables set, each at
    the rotation's head; with two linked, which one a rotation tries first
    is the database's row order. Another provider's variable left set by
    an earlier test in the same worker (SMTP2go's, in gate 06) made this
    test reach SMTP2go, so every other email provider's variables are
    cleared here."""
    import importlib
    import pkgutil

    import zephyrex.extensions.email as email_package
    from zephyrex.extensions.email.EXT_EMail import AbstractEmailProvider

    for module in pkgutil.iter_modules(email_package.__path__):
        if module.name.startswith("PRV_") and not module.name.endswith("_test"):
            importlib.import_module(f"zephyrex.extensions.email.{module.name}")

    def providers(cls: type) -> list:
        found: list[type] = []
        sub: type
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(providers(sub))
        return found

    for provider in providers(AbstractEmailProvider):
        for variable in getattr(provider, "_env", None) or {}:
            if not variable.startswith("SENDGRID_"):
                monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("SENDGRID_API_KEY", "SG.test-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "noreply@example.com")
    isolated_extension_server("email")
    EXT_EMail._root_rotation_cache = None
    yield ModelRegistry.attached()
    EXT_EMail._root_rotation_cache = None


def test_rotation_reaches_the_concrete_provider(configured_email_registry):
    """Rotations used to receive abstract base methods (running the stub,
    not the provider) or, for async abilities, un-awaited coroutines that
    bypassed failover. provider_call resolves each rotated instance to its
    concrete provider class, and arotate awaits the result inside the
    attempt."""
    import asyncio

    root = EXT_EMail.root
    assert root is not None

    result = asyncio.run(
        root.arotate(EXT_EMail.provider_call("get_platform_name", pass_instance=False))
    )

    assert result == "SendGrid"


def test_root_is_none_for_an_extension_with_no_root_rotation(email_registry):
    from zephyrex.extensions.metadata.EXT_Metadata import MetadataExtension

    assert MetadataExtension.root is None


def test_a_deleted_provider_instance_is_not_linked_into_the_root_rotation(
    configured_email_registry,
):
    """The rotation seed data lists live instances only: a soft-deleted one
    used to be read back by its 2.0 select and linked in again."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from zephyrex.logic.BLL_Providers import ProviderInstanceModel

    linked = EXT_EMail.get_rotation_provider_instances_seed_data()
    assert linked
    instance_id = linked[0]["provider_instance_id"]

    registry = configured_email_registry
    ProviderInstance = ProviderInstanceModel.DB(registry.DB.manager.Base)
    session = registry.DB.session()
    try:
        instance = session.execute(
            select(ProviderInstance).where(ProviderInstance.id == instance_id)
        ).scalar_one()
        instance.deleted_at = datetime.now(timezone.utc)
        session.commit()
    finally:
        session.close()

    relinked = EXT_EMail.get_rotation_provider_instances_seed_data()
    assert instance_id not in {row["provider_instance_id"] for row in relinked}

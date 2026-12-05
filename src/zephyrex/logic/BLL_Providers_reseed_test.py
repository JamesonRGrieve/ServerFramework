# SPDX-License-Identifier: AGPL-3.0-or-later
"""A restart does not add root-rotation links.

The seeder runs at every boot. Its root-rotation links carried no id,
name or email, so its existence check never ran for them and each boot
could add another set: a production rotation would grow duplicate links
with every restart. Two boots on one database file must leave the same
number of links.

Its proof ran at the base commit 9299e39a (gate 07c); it now builds its
apps through ``zephyrex.testing.apps``."""

from __future__ import annotations

import uuid
from typing import Any, List

import pytest

from zephyrex.logic.BLL_Providers import (
    ProviderInstanceModel,
    RotationModel,
    RotationProviderInstanceModel,
)
from zephyrex.pydantic2.registry import ModelRegistry

ROTATION = "Root_Email"


def root_links(registry: Any) -> List[str]:
    """The instance names of Root_Email's live links, one per link row."""
    base = registry.DB.manager.Base
    RotationDB = RotationModel.DB(base)
    LinkDB = RotationProviderInstanceModel.DB(base)
    InstanceDB = ProviderInstanceModel.DB(base)
    session = registry.DB.session()
    try:
        return [
            name
            for (name,) in session.query(InstanceDB.name)
            .join(LinkDB, LinkDB.provider_instance_id == InstanceDB.id)
            .join(RotationDB, RotationDB.id == LinkDB.rotation_id)
            .filter(RotationDB.name == ROTATION, LinkDB.deleted_at.is_(None))
            .all()
        ]
    finally:
        session.close()


@pytest.fixture
def boot_on_one_database(monkeypatch):
    """Boot the email app on one database file of its own, as often as
    asked: a server restarting. Each boot's app is disposed before the
    next, and it returns the links that boot left."""
    from fastapi.testclient import TestClient

    from zephyrex.testing.apps import built_app
    from zephyrex.testing.fixtures import prepare_test_registry

    monkeypatch.setenv("SENDGRID_API_KEY", "SG.test-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "noreply@example.com")
    prefix = f"test.reseed.{uuid.uuid4().hex[:12]}"

    def boot() -> List[str]:
        prepare_test_registry()
        with built_app(db_prefix=prefix, extensions="email") as app:
            TestClient(app)
            registry = ModelRegistry.attached()
            assert registry is not None
            return root_links(registry)

    return boot


def test_a_restart_adds_no_root_rotation_link(boot_on_one_database):
    first = boot_on_one_database()
    assert first, "the configured provider was not linked at all"
    second = boot_on_one_database()
    third = boot_on_one_database()
    assert sorted(second) == sorted(first)
    assert sorted(third) == sorted(first)

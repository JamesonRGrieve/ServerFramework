# SPDX-License-Identifier: AGPL-3.0-or-later
"""A restart does not add root-rotation links.

The seeder runs at every boot. Its root-rotation links carried no id,
name or email, so its existence check never ran for them and each boot
could add another set: a production rotation would grow duplicate links
with every restart. Two boots on one database file must leave the same
number of links.

Uses only names that existed before the fix, so it runs on the base
commit as the proof."""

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
    asked: a server restarting."""
    from fastapi.testclient import TestClient

    from zephyrex.app import instance
    from zephyrex.testing.fixtures import dispose_test_app, prepare_test_registry

    monkeypatch.setenv("SENDGRID_API_KEY", "SG.test-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "noreply@example.com")
    prefix = f"test.reseed.{uuid.uuid4().hex[:12]}"
    built: List[Any] = []

    def boot() -> Any:
        if built:
            dispose_test_app(built[-1])
        prepare_test_registry()
        app = instance(db_prefix=prefix, extensions="email")
        built.append(app)
        TestClient(app)
        registry = ModelRegistry.attached()
        assert registry is not None
        return registry

    yield boot
    if built:
        dispose_test_app(built[-1])


def test_a_restart_adds_no_root_rotation_link(boot_on_one_database):
    first = root_links(boot_on_one_database())
    assert first, "the configured provider was not linked at all"
    second = root_links(boot_on_one_database())
    third = root_links(boot_on_one_database())
    assert sorted(second) == sorted(first)
    assert sorted(third) == sorted(first)

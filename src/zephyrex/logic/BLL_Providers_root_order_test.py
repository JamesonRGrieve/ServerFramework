# SPDX-License-Identifier: AGPL-3.0-or-later
"""A root rotation's seeded links are chained in a stable order.

The seeder linked every configured provider's root instance at the
rotation's head (``parent_id`` None for each), so with two configured the
one tried first was whatever order the database returned the rows in,
and the links carried no id, so a reseed could not tell they existed.
Now they are chained (each link's parent the one before) by declared
``priority``, then provider name, each with an id derived from its
rotation and instance: the same order on every fresh database, and a
reseed adds nothing."""

from __future__ import annotations

import uuid
from typing import Any, List

import pytest

from zephyrex.logic.BLL_Providers import (
    RotationModel,
    RotationProviderInstanceModel,
    _root_link_order,
    _root_rotation_links,
    root_instance_name,
    root_rotation_name,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel
from zephyrex.pydantic2.registry import ModelRegistry

ROTATION = root_rotation_name("email")
EXPECTED = [root_instance_name("sendgrid"), root_instance_name("smtp2go")]


def chain(registry: Any) -> List[str]:
    """The root email rotation's instance names, head first, by parentage;
    and every live link of it, so duplicates show."""
    base = registry.DB.manager.Base
    RotationDB = RotationModel.DB(base)
    LinkDB = RotationProviderInstanceModel.DB(base)
    InstanceDB = ProviderInstanceModel.DB(base)
    session = registry.DB.session()
    try:
        rotation_id = (
            session.query(RotationDB.id).filter(RotationDB.name == ROTATION).scalar()
        )
        links = (
            session.query(LinkDB.id, LinkDB.parent_id, InstanceDB.name)
            .join(InstanceDB, InstanceDB.id == LinkDB.provider_instance_id)
            .filter(LinkDB.rotation_id == rotation_id, LinkDB.deleted_at.is_(None))
            .all()
        )
    finally:
        session.close()
    by_parent = {parent: (link_id, name) for link_id, parent, name in links}
    assert len(by_parent) == len(links), "two links share a parent"
    ordered, parent = [], None
    while parent in by_parent:
        parent, name = by_parent[parent]
        ordered.append(name)
    assert len(ordered) == len(links), "a link is off the chain"
    return ordered


@pytest.fixture
def two_providers(monkeypatch):
    """Boot email apps, each on a database of its own (a fresh file, not
    the worker's shared one), with SendGrid and SMTP2go both configured."""
    from fastapi.testclient import TestClient

    from zephyrex.app import instance
    from zephyrex.testing.fixtures import dispose_test_app, prepare_test_registry

    monkeypatch.setenv("SENDGRID_API_KEY", "SG.test-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setenv("SMTP2GO_API_KEY", "api-test-key")
    monkeypatch.setenv("SMTP2GO_FROM_EMAIL", "noreply@example.com")
    built: List[Any] = []

    def boot() -> Any:
        prepare_test_registry()
        app = instance(
            db_prefix=f"test.rootorder.{uuid.uuid4().hex[:12]}", extensions="email"
        )
        built.append(app)
        TestClient(app)
        registry = ModelRegistry.attached()
        assert registry is not None
        return registry

    yield boot
    for app in built:
        dispose_test_app(app)


def test_two_configured_providers_rotate_in_one_order(two_providers):
    first = chain(two_providers())
    second = chain(two_providers())
    assert first == second
    assert [n for n in first if n in EXPECTED] == EXPECTED


def test_a_reseed_adds_no_link_and_keeps_the_order(two_providers):
    registry = two_providers()
    before = chain(registry)
    registry._seed()
    assert chain(registry) == before


def test_a_rotation_that_has_links_is_left_alone(two_providers):
    registry = two_providers()
    providers = registry.extension_registry.extension_providers["email"]
    assert _root_rotation_links(registry, "email", providers) == []


def test_order_is_priority_then_name():
    class Named:
        def __init__(self, name: str, priority: Any = None) -> None:
            self.name = name
            if priority is not None:
                self.priority = priority

    providers = [Named("b"), Named("a"), Named("z", 2), Named("y", 1)]
    names = [p.name for p in sorted(providers, key=_root_link_order)]
    assert names == ["y", "z", "a", "b"]

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A brand-new database is fully seeded by its first boot. Rows that name
their parent (an ability its extension, a provider instance its provider)
used to be skipped when the parent was seeded later in the same boot, and
appeared only after a restart."""

import uuid

import pytest
from sqlalchemy import func, select

from zephyrex.lib.Environment import refresh_settings
from zephyrex.logic.BLL_Extensions import AbilityModel, ExtensionModel
from zephyrex.logic.BLL_Providers import (
    ProviderExtensionModel,
    ProviderInstanceModel,
    ProviderModel,
)


def _count(registry, model) -> int:
    db_cls = model.DB(registry.DB.manager.Base)
    session = registry.DB.session()
    return int(session.execute(select(func.count()).select_from(db_cls)).scalar())


def test_seeding_that_fails_leaves_no_row_behind(request, tmp_path, monkeypatch):
    """Each row used to be committed as it was created, so a boot that failed
    halfway left the first half (SFO #140)."""
    from zephyrex.database import StaticSeeder
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    refresh_settings()
    try:
        prepare_test_registry()
        app = build_for(
            request,
            db_prefix=f"test.seed_rollback.{uuid.uuid4().hex[:8]}",
            extensions="email",
        )
        registry = app.state.model_registry
        name = f"rollback-{uuid.uuid4().hex[:8]}"
        monkeypatch.setattr(
            ExtensionModel,
            "seed_data",
            classmethod(lambda cls, model_registry=None: [{"name": name}]),
        )

        def seeded() -> int:
            db_cls = ExtensionModel.DB(registry.DB.manager.Base)
            with registry.DB.manager._get_db_session() as session:
                found = session.execute(
                    select(func.count()).select_from(db_cls).where(db_cls.name == name)
                )
                return int(found.scalar())

        seed_model = StaticSeeder.seed_model
        during = []

        def fails_after_extensions(model_class, *args):
            batch = seed_model(model_class, *args)
            if model_class is ExtensionModel.DB(registry.DB.manager.Base):
                during.append(seeded())
                raise RuntimeError("the database went away")
            return batch

        with monkeypatch.context() as patch:
            patch.setattr(StaticSeeder, "seed_model", fails_after_extensions)
            with pytest.raises(RuntimeError, match="went away"):
                registry._seed()
        assert during == [1]
        assert seeded() == 0

        registry._seed()
        assert seeded() == 1
    finally:
        monkeypatch.delenv("DATABASE_PATH")
        refresh_settings()


def test_the_first_boot_seeds_every_row(request, tmp_path, monkeypatch):
    from zephyrex.testing.apps import build_for
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    refresh_settings()
    try:
        prepare_test_registry()
        app = build_for(
            request,
            db_prefix=f"test.first_boot.{uuid.uuid4().hex[:8]}",
            extensions="email",
        )
        registry = app.state.model_registry

        providers = _count(registry, ProviderModel)
        assert _count(registry, ExtensionModel) >= 1
        assert providers >= 1
        # Children of those rows, seeded in the same boot:
        assert _count(registry, AbilityModel) >= 1
        assert _count(registry, ProviderExtensionModel) == providers
        assert _count(registry, ProviderInstanceModel) == providers
    finally:
        monkeypatch.delenv("DATABASE_PATH")
        refresh_settings()

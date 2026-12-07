# SPDX-License-Identifier: AGPL-3.0-or-later
"""Seeding again after a seeded row was soft-deleted leaves it deleted: no
row comes back and none is added beside it."""

from datetime import datetime, timezone

from sqlalchemy import func, select

from zephyrex.database.StaticSeeder import get_provider_by_name, seed_model
from zephyrex.logic.BLL_Providers import ProviderModel
from zephyrex.pydantic2.registry import ModelRegistry


def test_reseeding_a_soft_deleted_row_inserts_nothing(isolated_extension_server):
    isolated_extension_server("email")
    registry = ModelRegistry.attached()
    assert registry is not None
    manager = registry.DB.manager
    Provider = ProviderModel.DB(manager.Base)
    every = select(Provider).execution_options(include_deleted=True)
    counted = (
        select(func.count())
        .select_from(Provider)
        .execution_options(include_deleted=True)
    )

    session = registry.DB.session()
    try:
        providers = session.scalars(every).all()
        assert providers
        names = {provider.name for provider in providers}
        for provider in providers:
            provider.deleted_at = datetime.now(timezone.utc)
        session.commit()
        before = session.scalar(counted)

        seed_model(Provider, session, manager, registry)
        session.expire_all()

        assert session.scalar(counted) == before
        assert session.scalars(select(Provider)).all() == []
        # The lookup placeholders resolve through still finds the row.
        for name in names:
            found = get_provider_by_name(session, name, manager)
            assert found is not None and found.deleted_at is not None
    finally:
        session.close()

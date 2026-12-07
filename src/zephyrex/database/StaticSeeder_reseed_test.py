# SPDX-License-Identifier: AGPL-3.0-or-later
"""A reseed of an already-seeded database is cheap and changes nothing.

Every boot with ``SEED_DATA=true`` seeds again (it creates the rows other
extensions need, an OAuth provider row among them), and the seeder asked
whether each seed item existed with a query of its own, after resolving
the item's parents with more: on a seeded database every one of those
answered "yes". It now reads each model's identifying values in one
batched query and skips an item it finds before resolving anything."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List

import pytest
from sqlalchemy import event, func, select

from zephyrex.database import StaticSeeder as static_seeder


@pytest.fixture
def seeded_registry(request: Any) -> Any:
    """An app with the email extension on a database of its own, booted
    (and so seeded) once; disposed at the test's teardown."""
    from fastapi.testclient import TestClient

    from zephyrex.pydantic2.registry import ModelRegistry
    from zephyrex.testing.apps import build_for
    from zephyrex.testing.fixtures import prepare_test_registry

    prepare_test_registry()
    app = build_for(
        request,
        db_prefix=f"test.reseed.{uuid.uuid4().hex[:12]}",
        extensions="email",
    )
    TestClient(app)
    registry = ModelRegistry.attached()
    assert registry is not None
    return registry


def _row_counts(registry: Any) -> Dict[str, int]:
    manager = registry.DB.manager
    session = manager.get_session()
    try:
        return {
            table.name: int(
                session.execute(select(func.count()).select_from(table)).scalar_one()
            )
            for table in manager.Base.metadata.sorted_tables
        }
    finally:
        session.close()


def test_a_reseed_reads_less_than_once_per_item_and_adds_nothing(
    seeded_registry: Any, monkeypatch: Any
) -> None:
    items: List[int] = []
    seed_items = static_seeder._seed_items

    def counted(model_class, pydantic_model, seed_list, *args: Any) -> Any:
        items.append(len(seed_list))
        return seed_items(model_class, pydantic_model, seed_list, *args)

    monkeypatch.setattr(static_seeder, "_seed_items", counted)
    before = _row_counts(seeded_registry)
    selects: List[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    engine = seeded_registry.DB.manager.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        seeded_registry._seed()
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert _row_counts(seeded_registry) == before
    seeded = sum(items)
    assert seeded > 20, items
    # One batched read per model (and per identifying field), not one or
    # more per item.
    assert len(selects) < seeded / 2, (len(selects), seeded)

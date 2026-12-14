# SPDX-License-Identifier: AGPL-3.0-or-later
"""lib.QueryBudget: a call that repeats a SELECT, reads too many rows or
lists a whole table is reported, on a real engine and real managers.

The three shapes are rpg-ai's (2026-12-10): a whole-table list filtered in
Python, a lookup per item inside a loop, and a list() with no filter."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from zephyrex.lib.QueryBudget import (
    Budget,
    QueryBudgetExceeded,
    budget_mode,
    collect_reports,
    current_report,
    query_scope,
    record_read,
    statement_shape,
)
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import create_user


@pytest.fixture
def engine() -> Any:
    # One in-memory database for every thread (the default pool gives each
    # thread its own, empty one).
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)"))
        for i in range(10):
            conn.execute(text("INSERT INTO t (id, v) VALUES (:i, 'x')"), {"i": i})
    yield engine
    engine.dispose()


def _select_each(engine: Any, count: int) -> None:
    with engine.connect() as conn:
        for i in range(count):
            conn.execute(text("SELECT v FROM t WHERE id = :i"), {"i": i})


def test_shape_collapses_whitespace_and_in_lists() -> None:
    a = statement_shape("SELECT id FROM t\n  WHERE id IN (?, ?, ?)")
    b = statement_shape("SELECT id FROM t WHERE id IN (?)")
    assert a == b == "SELECT id FROM t WHERE id IN (…)"


def test_a_select_repeated_past_the_budget_raises(engine: Any) -> None:
    with pytest.raises(QueryBudgetExceeded) as broke:
        with query_scope("roll", Budget(max_repeats=5), mode="raise"):
            _select_each(engine, 6)
    assert "the same SELECT ran 6 times" in str(broke.value)
    assert "SELECT v FROM t WHERE id" in str(broke.value)
    assert str(broke.value).startswith("roll broke its query budget")


def test_a_select_at_the_budget_passes(engine: Any) -> None:
    with query_scope("roll", Budget(max_repeats=5), mode="raise") as report:
        _select_each(engine, 5)
    assert report is not None and report.statements == 5


def test_distinct_selects_are_not_an_n_plus_one(engine: Any) -> None:
    with query_scope("roll", Budget(max_repeats=1), mode="raise") as report:
        with engine.connect() as conn:
            conn.execute(text("SELECT v FROM t WHERE id = 1"))
            conn.execute(text("SELECT id FROM t WHERE v = 'x'"))
    assert report is not None and report.statements == 2


def test_writes_are_counted_but_never_an_n_plus_one(engine: Any) -> None:
    with query_scope("batch", Budget(max_repeats=1), mode="raise") as report:
        with engine.begin() as conn:
            for i in range(20, 25):
                conn.execute(text("INSERT INTO t (id, v) VALUES (:i, 'y')"), {"i": i})
    assert report is not None
    assert report.statements == 5 and not report.selects


def test_log_mode_warns_and_does_not_raise(
    engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zephyrex.lib import QueryBudget

    warned: list = []
    monkeypatch.setattr(QueryBudget.logger, "warning", warned.append)
    with query_scope("roll", Budget(max_repeats=2), mode="log"):
        _select_each(engine, 3)
    assert len(warned) == 1 and "ran 3 times" in warned[0]


def test_off_records_nothing(engine: Any) -> None:
    with query_scope("roll", Budget(max_repeats=1), mode="off") as report:
        _select_each(engine, 3)
        assert current_report() is None
    assert report is None


def test_rows_past_the_budget_name_the_tables() -> None:
    with pytest.raises(QueryBudgetExceeded) as broke:
        with query_scope("roll", Budget(max_rows=100), mode="raise"):
            record_read("traits", 90)
            record_read("person_traits", 20)
    assert "read 110 rows (budget 100): traits 90, person_traits 20" in str(broke.value)


def test_a_nested_scope_records_on_its_own(engine: Any) -> None:
    with query_scope("outer", Budget(max_repeats=3), mode="raise") as outer:
        _select_each(engine, 2)
        with query_scope("inner", Budget(max_repeats=3), mode="raise") as inner:
            _select_each(engine, 3)
        _select_each(engine, 1)
    assert outer is not None and inner is not None
    assert outer.statements == 3 and inner.statements == 3


def test_work_after_the_scope_closed_is_not_counted(engine: Any) -> None:
    with query_scope("request", mode="raise") as report:
        pass
    assert report is not None
    report.record_statement("SELECT 1")
    report.record_read("t", 5)
    assert report.statements == 0 and report.rows == 0


def test_reports_closed_on_another_thread_are_collected(engine: Any) -> None:
    """A test client serves requests on its own thread: the test's context
    never reaches the request's scope, so its report comes by collection."""
    import threading

    def request() -> None:
        with query_scope("GET /x", mode="log"):
            _select_each(engine, 2)

    with collect_reports() as reports:
        worker = threading.Thread(target=request)
        worker.start()
        worker.join()
    with query_scope("after", mode="log"):
        _select_each(engine, 1)
    assert [r.label for r in reports] == ["GET /x"]
    assert reports[0].statements == 2


def test_a_statement_on_the_event_loop_names_its_caller(engine: Any) -> None:
    """rpg-ai dev (2026-12-14): async abilities read through managers on the
    loop, and every request on the worker waited for each read."""
    import asyncio

    async def ability() -> None:
        with query_scope("ability rpg.roll", Budget(), mode="raise"):
            _select_each(engine, 2)

    with pytest.raises(QueryBudgetExceeded) as broke:
        asyncio.run(ability())
    message = str(broke.value)
    assert "ran 2 statement(s) on the event loop's thread" in message
    assert "QueryBudget_test.py" in message and "_select_each" in message


def test_a_statement_run_off_the_loop_is_not_reported(engine: Any) -> None:
    import asyncio

    async def ability() -> Any:
        with query_scope("ability rpg.roll", Budget(), mode="raise") as report:
            await asyncio.to_thread(_select_each, engine, 2)
        return report

    report = asyncio.run(ability())
    assert report.statements == 2 and not report.on_loop


def test_mode_defaults_to_log_outside_production_and_off_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QUERY_BUDGET_MODE", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    assert budget_mode() == "log"
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert budget_mode() == "off"
    monkeypatch.setenv("QUERY_BUDGET_MODE", "raise")
    assert budget_mode() == "raise"
    monkeypatch.setenv("QUERY_BUDGET_MODE", "bogus")
    assert budget_mode() == "off"


def test_settings_set_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUERY_BUDGET_MAX_REPEATS", "7")
    monkeypatch.setenv("QUERY_BUDGET_MAX_ROWS", "not a number")
    monkeypatch.setenv("QUERY_BUDGET_UNFILTERED", "false")
    monkeypatch.setenv("QUERY_BUDGET_ON_LOOP", "off")
    budget = Budget.from_settings()
    assert budget.max_repeats == 7
    assert budget.max_rows == Budget().max_rows
    assert budget.unfiltered_lists is False
    assert budget.loop_statements is False


# --- real managers -------------------------------------------------------


def _teams(server: Any, model_registry: Any) -> TeamManager:
    owner = create_user(server)
    return TeamManager(requester_id=owner.id, model_registry=model_registry)


def test_an_unfiltered_manager_list_is_reported(
    server: Any, model_registry: Any
) -> None:
    teams = _teams(server, model_registry)
    with pytest.raises(QueryBudgetExceeded) as broke:
        with query_scope("items", Budget(), mode="raise"):
            teams.list()
    assert f"listed {teams.DB.__tablename__} with no filter and no limit" in str(
        broke.value
    )


@pytest.mark.parametrize(
    "read",
    [
        {"limit": 10},
        {"page": 1, "page_size": 10},
        {"name": "nobody"},
        {"filters": "tagged"},
    ],
    ids=["limit", "page", "criteria", "filters"],
)
def test_a_filtered_or_limited_list_is_not_unfiltered(
    server: Any, model_registry: Any, read: dict
) -> None:
    teams = _teams(server, model_registry)
    if read.get("filters") == "tagged":
        read = {"filters": [teams.DB.name == "nobody"]}
    with query_scope("items", Budget(), mode="raise") as report:
        teams.list(**read)
    assert report is not None and not report.unfiltered


def test_rows_a_manager_list_returns_are_counted(
    server: Any, model_registry: Any
) -> None:
    teams = _teams(server, model_registry)
    tag = uuid.uuid4().hex[:8]
    for index in range(3):
        teams.create(name=f"qb-{tag}-{index}", description=tag)
    with query_scope("items", Budget(), mode="raise") as report:
        found = teams.list(filters=[teams.DB.description == tag])
    assert len(found) == 3
    assert report is not None
    assert report.rows_by_table[teams.DB.__tablename__] == 3


def test_a_lookup_per_item_is_caught_through_a_manager(
    server: Any, model_registry: Any
) -> None:
    """rpg-ai's second shape: one list() per id inside a loop."""
    teams = _teams(server, model_registry)
    tag = uuid.uuid4().hex[:8]
    ids = [teams.create(name=f"qb-{tag}-{i}", description=tag).id for i in range(4)]
    with pytest.raises(QueryBudgetExceeded) as broke:
        with query_scope("roll", Budget(max_repeats=3), mode="raise"):
            for team_id in ids:
                teams.list(id=team_id)
    assert "the same SELECT ran" in str(broke.value)
    # The batched read is one shape run once.
    with query_scope("roll", Budget(max_repeats=3), mode="raise"):
        teams.list(filters=[teams.DB.id.in_(ids)])

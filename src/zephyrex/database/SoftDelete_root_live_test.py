# SPDX-License-Identifier: AGPL-3.0-or-later
"""ROOT's reads are live like everyone's: soft-deleted rows only inside
``audit_reads()`` or with ``include_deleted=True``.

ROOT's reads used to include tombstones by default, so every trusted read
as ROOT had to filter ``deleted_at IS NULL`` by hand, and the ones that did
not (a ROOT-owned agent kept using a deleted provider instance; 141 such
reads in src/ at the sweep) acted on deleted rows. A ``get`` that misses a
soft-deleted row answers 410 (451 when privacy-erased) to a requester who
could view it and 404 to anyone else."""

import uuid
from contextlib import contextmanager
from typing import Any, Iterator, List

import pytest
from fastapi import HTTPException
from sqlalchemy import Boolean, Column, String, event, inspect, text
from sqlalchemy.orm import declarative_base

from zephyrex.database.AbstractDatabaseEntity import (
    BaseMixin,
    UpdateMixin,
    db_call,
    live_reads,
)

try:
    from zephyrex.database.AbstractDatabaseEntity import audit_reads
except ImportError:  # before the inversion ROOT's reads were audit reads anyway,
    # so the guard fails there on what it checks, not on this import.
    from contextlib import nullcontext as audit_reads  # type: ignore[assignment]
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import create_team, create_user

ROOT = "ROOT_ID"


@contextmanager
def _statements(engine: Any) -> Iterator[List[str]]:
    """Every SQL statement ``engine`` runs inside the block."""
    seen: List[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _reads_of(seen: List[str], table: str) -> List[str]:
    """The SELECTs among ``seen`` that read ``table``."""
    return [
        s
        for s in seen
        if s.lstrip().upper().startswith("SELECT")
        and (f"FROM {table}" in s or f'FROM "{table}"' in s)
    ]


def _filters_live(statement: str, table: str) -> bool:
    return (
        f"{table}.deleted_at IS NULL" in statement
        or f'"{table}".deleted_at IS NULL' in statement
    )


def _soft_delete_models(model_registry: Any) -> List[Any]:
    """Every class mapped on the app's base that has ``deleted_at`` and the
    CRUD classmethods, and whose table this database has."""
    manager = model_registry.DB.manager
    tables = set(inspect(manager.get_setup_engine()).get_table_names())
    found = []
    for mapper in manager.Base.registry.mappers:
        cls = mapper.class_
        if (
            "deleted_at" in mapper.columns
            and issubclass(cls, BaseMixin)
            and cls.__tablename__ in tables
            and not mapper.inherits
        ):
            found.append(cls)
    return sorted(found, key=lambda cls: cls.__tablename__)


def _read_everything(cls: Any, model_registry: Any, **flags: Any) -> None:
    root = env(ROOT)
    db_call(cls, "list")(root, model_registry, return_type="db", limit=1, **flags)
    db_call(cls, "count")(root, model_registry, **flags)
    db_call(cls, "exists")(root, model_registry, **flags)
    db_call(cls, "get")(
        root,
        model_registry,
        return_type="db",
        allow_nonexistent=True,
        id=str(uuid.uuid4()),
        **flags,
    )


def test_every_soft_delete_model_reads_live_for_root(model_registry: Any) -> None:
    """The guard: for each model, ROOT's list, count, exists and get filter
    its own ``deleted_at IS NULL`` unless asked for tombstones."""
    engine = model_registry.DB.manager.engine
    models = _soft_delete_models(model_registry)
    assert len(models) > 10, [m.__tablename__ for m in models]
    leaking, hiding = [], []
    for cls in models:
        table = cls.__tablename__
        with _statements(engine) as seen:
            _read_everything(cls, model_registry)
        reads = _reads_of(seen, table)
        if len(reads) < 4 or not all(_filters_live(s, table) for s in reads):
            leaking.append(table)
        for label, flags, audit in (
            ("audit_reads", {}, True),
            ("include_deleted", {"include_deleted": True}, False),
        ):
            with _statements(engine) as seen:
                if audit:
                    with audit_reads():
                        _read_everything(cls, model_registry)
                else:
                    _read_everything(cls, model_registry, **flags)
            reads = _reads_of(seen, table)
            if not reads or any(_filters_live(s, table) for s in reads):
                hiding.append(f"{table} ({label})")
    assert leaking == [], f"ROOT reads tombstones by default: {leaking}"
    assert hiding == [], f"tombstones not reachable when asked for: {hiding}"


@pytest.fixture
def deleted_team(server: Any, model_registry: Any) -> Any:
    """A team its creator soft-deleted, with the creator and a stranger."""
    creator, stranger = create_user(server), create_user(server)
    name = f"tomb {uuid.uuid4().hex[:8]}"
    team = create_team(server, creator.id, name=name)
    Team = TeamModel.DB(model_registry.DB.manager.Base)
    Team.delete(requester_id=creator.id, model_registry=model_registry, id=team.id)
    return {
        "Team": Team,
        "id": team.id,
        "name": name,
        "creator": creator.id,
        "stranger": stranger.id,
    }


def _reads(t: Any, model_registry: Any, requester: str, **flags: Any) -> tuple:
    Team = t["Team"]
    got = Team.get(
        requester_id=requester,
        model_registry=model_registry,
        return_type="db",
        allow_nonexistent=True,
        id=t["id"],
        **flags,
    )
    listed = Team.list(
        requester_id=requester,
        model_registry=model_registry,
        return_type="db",
        name=t["name"],
        **flags,
    )
    counted = Team.count(
        requester_id=requester, model_registry=model_registry, name=t["name"], **flags
    )
    by_id = Team.exists(
        requester_id=requester, model_registry=model_registry, id=t["id"], **flags
    )
    by_name = Team.exists(
        requester_id=requester, model_registry=model_registry, name=t["name"], **flags
    )
    return (
        got.id if got is not None else None,
        [row.id for row in listed],
        counted,
        by_id,
        by_name,
    )


def test_root_does_not_read_a_deleted_row_by_default(
    deleted_team: Any, model_registry: Any
) -> None:
    assert _reads(deleted_team, model_registry, env(ROOT)) == (
        None,
        [],
        0,
        False,
        False,
    )


def test_root_reads_it_inside_audit_reads(
    deleted_team: Any, model_registry: Any
) -> None:
    team = deleted_team["id"]
    with audit_reads():
        assert _reads(deleted_team, model_registry, env(ROOT)) == (
            team,
            [team],
            1,
            True,
            True,
        )
        # live_reads, kept for older callers, restores live reads inside.
        with live_reads():
            assert _reads(deleted_team, model_registry, env(ROOT)) == (
                None,
                [],
                0,
                False,
                False,
            )


def test_root_reads_it_with_include_deleted(
    deleted_team: Any, model_registry: Any
) -> None:
    team = deleted_team["id"]
    assert _reads(deleted_team, model_registry, env(ROOT), include_deleted=True) == (
        team,
        [team],
        1,
        True,
        True,
    )


def test_audit_reads_gives_no_one_else_tombstones(
    deleted_team: Any, model_registry: Any
) -> None:
    with audit_reads():
        assert _reads(deleted_team, model_registry, deleted_team["creator"]) == (
            None,
            [],
            0,
            False,
            False,
        )


def _get_status(t: Any, model_registry: Any, requester: str) -> int:
    with pytest.raises(HTTPException) as refused:
        t["Team"].get(requester_id=requester, model_registry=model_registry, id=t["id"])
    return int(refused.value.status_code)


def test_a_deleted_row_is_gone_to_whoever_could_view_it(
    deleted_team: Any, model_registry: Any
) -> None:
    """410 to ROOT; 404 to a stranger, who is not told the row ever existed."""
    assert _get_status(deleted_team, model_registry, env(ROOT)) == 410
    assert _get_status(deleted_team, model_registry, deleted_team["stranger"]) == 404


def test_a_privacy_erased_row_is_451(model_registry: Any) -> None:
    """A model with ``privacy_erased`` (a consumer's; none in the framework
    has one) answers 451 once erased and deleted."""
    base = declarative_base()

    class Letter(base, BaseMixin, UpdateMixin):  # type: ignore[valid-type, misc]
        __tablename__ = f"erased_letters_{uuid.uuid4().hex[:6]}"
        id = Column(String, primary_key=True)
        name = Column(String)
        privacy_erased = Column(Boolean, default=False)

    engine = model_registry.DB.manager.get_setup_engine()
    Letter.__table__.create(engine)
    try:
        root = env(ROOT)
        letter = Letter.create(root, model_registry, return_type="db", name="dear")
        Letter.delete(root, model_registry, id=letter.id)
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"UPDATE {Letter.__tablename__} SET privacy_erased = 1 "
                    "WHERE id = :id"
                ),
                {"id": letter.id},
            )
        with pytest.raises(HTTPException) as refused:
            Letter.get(root, model_registry, id=letter.id)
        assert refused.value.status_code == 451
    finally:
        Letter.__table__.drop(engine)

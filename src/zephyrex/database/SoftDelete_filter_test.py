# SPDX-License-Identifier: AGPL-3.0-or-later
"""The soft-delete auto-filter (``_soft_delete_criteria``) leaves tombstones
out of every ORM read and decides per entity whether a read already filters
its own.

The holes this closes: any ``deleted_at`` anywhere in the WHERE clause, even
another table's inside a subquery (a permission filter's live teams), made
the filter skip every entity of the query; and the filter ran only for
legacy ``Query`` objects, so a 2.0 ``select()`` and every relationship load
returned the deleted rows too."""

from datetime import datetime
from typing import Any, Iterable, Iterator, List

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    String,
    create_engine,
    exists,
    func,
    select,
)
from sqlalchemy.orm import (
    Session,
    aliased,
    declarative_base,
    relationship,
    selectinload,
)

from zephyrex.database.AbstractDatabaseEntity import SoftDeleteMixin, include_deleted

Base = declarative_base()


class Folder(Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "soft_delete_filter_folders"
    id = Column(String, primary_key=True)
    notes = relationship("Note", back_populates="folder")


class Note(Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "soft_delete_filter_notes"
    id = Column(String, primary_key=True)
    folder_id = Column(String, ForeignKey("soft_delete_filter_folders.id"))
    folder = relationship(Folder, back_populates="notes")


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    gone = datetime(2026, 1, 1)
    session.add_all(
        [
            Folder(id="open"),
            Folder(id="binned", deleted_at=gone),
            Note(id="live", folder_id="open"),
            Note(id="deleted", folder_id="open", deleted_at=gone),
        ]
    )
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _ids(rows: Iterable[Any]) -> List[str]:
    return sorted(str(row.id) for row in rows)


def test_a_plain_read_leaves_tombstones_out(db: Session) -> None:
    assert _ids(db.query(Note).all()) == ["live"]


def test_another_tables_deleted_at_in_a_subquery_still_filters(db: Session) -> None:
    live_folders: Any = select(Folder.id).where(Folder.deleted_at.is_(None))
    rows = db.query(Note).filter(Note.folder_id.in_(live_folders)).all()
    assert _ids(rows) == ["live"]


def test_another_tables_deleted_at_in_an_exists_still_filters(db: Session) -> None:
    in_live_folder = exists().where(
        Folder.id == Note.folder_id, Folder.deleted_at.is_(None)
    )
    assert _ids(db.query(Note).filter(in_live_folder).all()) == ["live"]


def test_a_joined_tables_deleted_at_does_not_stand_for_the_entitys(
    db: Session,
) -> None:
    rows = (
        db.query(Note)
        .join(Folder, Folder.id == Note.folder_id)
        .filter(Folder.deleted_at.is_(None))
        .all()
    )
    assert _ids(rows) == ["live"]


def test_the_entitys_own_deleted_at_filter_is_kept(db: Session) -> None:
    """A query that asks for tombstones by its own column gets them."""
    rows = db.query(Note).filter(Note.deleted_at.isnot(None)).all()
    assert _ids(rows) == ["deleted"]


def test_an_alias_reads_by_its_own_deleted_at(db: Session) -> None:
    note = aliased(Note)
    assert _ids(db.query(note).all()) == ["live"]
    assert _ids(db.query(note).filter(note.deleted_at.isnot(None)).all()) == ["deleted"]


def test_a_2_0_select_leaves_tombstones_out(db: Session) -> None:
    assert _ids(db.scalars(select(Note)).all()) == ["live"]
    assert _ids(db.execute(select(Note)).scalars().all()) == ["live"]
    assert db.scalar(select(func.count()).select_from(Note)) == 1
    assert db.scalars(select(Note.id)).all() == ["live"]


def test_a_2_0_select_by_its_own_deleted_at_gets_the_tombstones(db: Session) -> None:
    rows = db.scalars(select(Note).where(Note.deleted_at.isnot(None))).all()
    assert _ids(rows) == ["deleted"]


def test_a_lazy_relationship_load_leaves_tombstones_out(db: Session) -> None:
    folder = db.scalars(select(Folder).where(Folder.id == "open")).one()
    assert _ids(folder.notes) == ["live"]


def test_a_selectin_relationship_load_leaves_tombstones_out(db: Session) -> None:
    folder = db.scalars(
        select(Folder).where(Folder.id == "open").options(selectinload(Folder.notes))
    ).one()
    assert _ids(folder.notes) == ["live"]


def test_a_many_to_one_to_a_deleted_parent_loads_nothing(db: Session) -> None:
    db.add(Note(id="in-bin", folder_id="binned"))
    db.commit()
    db.expire_all()
    note = db.scalars(select(Note).where(Note.id == "in-bin")).one()
    assert note.folder is None


def test_the_include_deleted_option_reads_tombstones(db: Session) -> None:
    """ROOT's reads inside ``audit_reads`` set it, as does
    ``include_deleted=True`` (``_should_include_deleted``)."""
    rows = db.scalars(select(Note).execution_options(include_deleted=True)).all()
    assert _ids(rows) == ["deleted", "live"]
    legacy = db.query(Note).execution_options(include_deleted=True).all()
    assert _ids(legacy) == ["deleted", "live"]


def test_the_include_deleted_session_scope_reads_tombstones(db: Session) -> None:
    with include_deleted(db):
        assert _ids(db.scalars(select(Note)).all()) == ["deleted", "live"]
        folder = db.scalars(select(Folder).where(Folder.id == "open")).one()
        assert _ids(folder.notes) == ["deleted", "live"]
    db.expire_all()
    assert _ids(db.scalars(select(Note)).all()) == ["live"]


def test_refreshing_a_loaded_tombstone_is_not_a_read(db: Session) -> None:
    """A row loaded under the opt-out stays refreshable after it."""
    with include_deleted(db):
        deleted = db.scalars(select(Note).where(Note.id == "deleted")).one()
    db.expire(deleted)
    assert deleted.folder_id == "open"

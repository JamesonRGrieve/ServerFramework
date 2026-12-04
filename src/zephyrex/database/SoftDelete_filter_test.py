# SPDX-License-Identifier: AGPL-3.0-or-later
"""The soft-delete auto-filter (``_soft_delete_before_compile``) decides per
entity whether a query already filters its tombstones.

The hole this closes: any ``deleted_at`` anywhere in the WHERE clause, even
another table's inside a subquery (a permission filter's live teams), made
the filter skip every entity of the query, so a read of live rows returned
the deleted ones too."""

from datetime import datetime
from typing import Iterator, List

import pytest
from sqlalchemy import Column, ForeignKey, String, create_engine, exists, select
from sqlalchemy.orm import Session, aliased, declarative_base

from zephyrex.database.AbstractDatabaseEntity import SoftDeleteMixin

Base = declarative_base()


class Folder(Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "soft_delete_filter_folders"
    id = Column(String, primary_key=True)


class Note(Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "soft_delete_filter_notes"
    id = Column(String, primary_key=True)
    folder_id = Column(String, ForeignKey("soft_delete_filter_folders.id"))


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


def _ids(rows: List[Note]) -> List[str]:
    return sorted(row.id for row in rows)


def test_a_plain_read_leaves_tombstones_out(db: Session) -> None:
    assert _ids(db.query(Note).all()) == ["live"]


def test_another_tables_deleted_at_in_a_subquery_still_filters(db: Session) -> None:
    live_folders = select(Folder.id).where(Folder.deleted_at.is_(None))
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

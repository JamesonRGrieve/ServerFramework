# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plain reads run without a transaction; everything else still has one
(zephyrex.database.LazyBegin).

The behaviour tests need a real PostgreSQL server and run under the
PostgresTestDatabases plugin (``ZEPHYREX_TEST_DATABASE=postgresql``); on
SQLite they skip and only the selection tests run.
"""

import os
from typing import Any, Iterator

import pytest
from sqlalchemy import Integer, String, create_engine, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from zephyrex.database import PostgresTestDatabases
from zephyrex.database.LazyBegin import OPTION, lazy_begin_engine, supported
from zephyrex.lib import Environment


class _Base(DeclarativeBase):
    pass


class LazyRow(_Base):
    __tablename__ = "lazy_begin_rows"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    note: Mapped[str] = mapped_column(String(40), default="")


# -- which engines -------------------------------------------------------------


def test_sqlite_keeps_its_engine():
    engine = create_engine("sqlite://")
    try:
        assert lazy_begin_engine(engine) is engine
    finally:
        engine.dispose()


def test_psycopg_at_read_committed_is_supported():
    pytest.importorskip("psycopg")
    for level in (None, "READ COMMITTED"):
        kwargs = {"isolation_level": level} if level else {}
        engine = create_engine("postgresql+psycopg://u@localhost/x", **kwargs)
        assert supported(engine), level
        assert lazy_begin_engine(engine).get_execution_options()[OPTION] is True


def test_another_isolation_level_keeps_its_transactions():
    pytest.importorskip("psycopg")
    engine = create_engine(
        "postgresql+psycopg://u@localhost/x", isolation_level="REPEATABLE READ"
    )
    assert not supported(engine)
    assert lazy_begin_engine(engine) is engine


def test_psycopg2_is_left_alone():
    """psycopg2's commit() sends nothing in autocommit: a manual BEGIN
    would never be committed."""
    pytest.importorskip("psycopg2")
    engine = create_engine("postgresql+psycopg2://u@localhost/x")
    assert lazy_begin_engine(engine) is engine


def test_the_setting_turns_it_off(monkeypatch):
    pytest.importorskip("psycopg")
    monkeypatch.setattr(Environment.settings, "DATABASE_LAZY_BEGIN", "false")
    engine = create_engine("postgresql+psycopg://u@localhost/x")
    assert lazy_begin_engine(engine) is engine


# -- on PostgreSQL ---------------------------------------------------------------


@pytest.fixture
def engine() -> Iterator[Engine]:
    if not PostgresTestDatabases.enabled():
        pytest.skip("needs PostgreSQL (the PostgresTestDatabases plugin)")
    name = PostgresTestDatabases.server_name("lazybegin")
    PostgresTestDatabases.ensure_database(name)
    host = os.environ.get("ZEPHYREX_TEST_PG_HOST", "localhost")
    port = os.environ.get("ZEPHYREX_TEST_PG_PORT", "5432")
    user = os.environ.get("ZEPHYREX_TEST_PG_USER", "sf_test")
    plain = create_engine(
        f"postgresql+psycopg://{user}@{host}:{port}/{name}",
        pool_size=3,
        max_overflow=0,
    )
    _Base.metadata.create_all(plain)
    with plain.begin() as connection:
        connection.execute(text("TRUNCATE lazy_begin_rows"))
    yield plain
    plain.dispose()


def _status(session: Session) -> str:
    raw: Any = session.connection().connection.dbapi_connection
    return str(raw.info.transaction_status.name)


def _count(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM lazy_begin_rows")
            ).scalar_one()
        )


def _in_transaction(session: Session) -> bool:
    """now() is the transaction's start: it differs from the statement's
    own start only inside a transaction begun earlier."""
    return not session.execute(
        select(func.now() == func.statement_timestamp())
    ).scalar_one()


def test_reads_open_no_transaction(engine):
    with Session(lazy_begin_engine(engine)) as session:
        session.execute(select(LazyRow)).all()
        assert _status(session) == "IDLE"
        assert not _in_transaction(session)
        session.get(LazyRow, 1)
        assert _status(session) == "IDLE"


def test_a_write_is_one_transaction_committed_together(engine):
    with Session(lazy_begin_engine(engine)) as session:
        session.execute(select(LazyRow)).all()
        session.add_all([LazyRow(id=1, note="a"), LazyRow(id=2, note="b")])
        session.flush()
        assert _status(session) == "INTRANS"
        assert _count(engine) == 0  # not yet visible to anyone else
        assert len(session.execute(select(LazyRow)).all()) == 2  # visible here
        session.commit()
        assert _status(session) == "IDLE"
    assert _count(engine) == 2


def test_a_rollback_discards_the_write(engine):
    with Session(lazy_begin_engine(engine)) as session:
        session.add(LazyRow(id=1))
        session.flush()
        session.rollback()
        assert _status(session) == "IDLE"
    assert _count(engine) == 0


def test_a_failed_write_rolls_back_and_the_connection_is_reused(engine):
    lazy = lazy_begin_engine(engine)
    with Session(lazy) as session:
        session.add(LazyRow(id=1))
        session.commit()
    with Session(lazy) as session:
        session.add(LazyRow(id=2))
        session.add(LazyRow(id=1))  # duplicate key
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
        assert _status(session) == "IDLE"
        assert [row.id for row in session.execute(select(LazyRow)).scalars()] == [1]
    assert _count(engine) == 1


def test_the_pool_gets_its_connection_back_as_it_lent_it(engine):
    """A unit of work takes its connection from the plain engine: it must
    not inherit autocommit or an open transaction from a lazy session."""
    single = create_engine(engine.url, pool_size=1, max_overflow=0)
    try:
        with Session(lazy_begin_engine(single)) as session:
            session.add(LazyRow(id=1))
            session.flush()
            lent = session.connection().connection.dbapi_connection
        with single.connect() as connection:
            raw = connection.connection.dbapi_connection
            assert raw is lent
            assert raw.autocommit is False
            assert raw.info.transaction_status.name == "IDLE"
            connection.execute(text("SELECT 1"))
            assert raw.info.transaction_status.name == "INTRANS"  # as before
    finally:
        single.dispose()
    assert _count(engine) == 0  # the unfinished write was rolled back


def test_a_locking_read_begins(engine):
    with Session(lazy_begin_engine(engine)) as session:
        session.execute(select(LazyRow).with_for_update()).all()
        assert _status(session) == "INTRANS"


def test_text_begins_and_a_transaction_setting_lasts(engine):
    """Tenant settings are set_config(..., true): they must last to the
    reads after them, so they begin a transaction."""
    with Session(lazy_begin_engine(engine)) as session:
        session.execute(text("SELECT set_config('app.lazy_probe', 'on', true)"))
        assert _status(session) == "INTRANS"
        setting = session.execute(select(func.current_setting("app.lazy_probe")))
        assert setting.scalar_one() == "on"


def test_a_streamed_read_begins(engine):
    """A server-side cursor needs a transaction."""
    lazy = lazy_begin_engine(engine)
    with Session(lazy) as session:
        session.add_all([LazyRow(id=n) for n in range(1, 6)])
        session.commit()
    with Session(lazy) as session:
        rows = session.execute(select(LazyRow).execution_options(yield_per=2))
        assert sorted(row.id for row in rows.scalars()) == [1, 2, 3, 4, 5]
        assert _status(session) == "INTRANS"


def test_a_savepoint_works(engine):
    with Session(lazy_begin_engine(engine)) as session:
        session.add(LazyRow(id=1))
        with session.begin_nested() as nested:
            session.add(LazyRow(id=2))
            session.flush()
            nested.rollback()
        session.commit()
    assert _count(engine) == 1


def test_a_read_sees_rows_another_connection_committed_meanwhile(engine):
    with Session(lazy_begin_engine(engine)) as session:
        assert (
            session.execute(select(func.count()).select_from(LazyRow)).scalar_one() == 0
        )
        other = create_engine(engine.url, pool_size=1, max_overflow=0)
        try:
            with other.begin() as connection:
                connection.execute(
                    text("INSERT INTO lazy_begin_rows (id, note) VALUES (7, '')")
                )
        finally:
            other.dispose()
        assert (
            session.execute(select(func.count()).select_from(LazyRow)).scalar_one() == 1
        )

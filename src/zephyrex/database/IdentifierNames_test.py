# SPDX-License-Identifier: AGPL-3.0-or-later
"""The identifier rule, and that fitting a name causes no schema drift on a
SQLite database created with the long name."""

from pathlib import Path

import pytest
from sqlalchemy import Column, ForeignKey, MetaData, String, Table, create_engine

from zephyrex.database.IdentifierNames import IDENTIFIER_MAX_BYTES, fit_identifier


@pytest.mark.parametrize("size", [1, 62, 63])
def test_a_name_that_fits_is_unchanged(size: int) -> None:
    name = "f" * size
    assert fit_identifier(name) == name


def test_a_name_one_byte_over_is_cut_to_the_limit() -> None:
    name = "f" * 64
    fitted = fit_identifier(name)
    assert len(fitted.encode()) == IDENTIFIER_MAX_BYTES
    assert fitted != name[:63]  # carries the hash, not a bare truncation


def test_the_rule_is_deterministic_and_keeps_long_names_apart() -> None:
    stem = "fk_" + "a" * 70
    first, second = fit_identifier(stem + "_one"), fit_identifier(stem + "_two")
    assert first != second
    assert fit_identifier(stem + "_one") == first
    assert first.startswith("fk_aaaa")


@pytest.mark.parametrize("prefix_bytes", [0, 1, 2])
def test_a_multibyte_name_is_cut_on_a_character_boundary(prefix_bytes: int) -> None:
    # Shift where the cut falls against the 2-byte characters.
    name = "x" * prefix_bytes + "é" * 40
    fitted = fit_identifier(name)
    assert len(fitted.encode()) <= IDENTIFIER_MAX_BYTES
    fitted.encode().decode("utf-8")  # whole characters only


def test_a_multibyte_name_that_fits_in_bytes_is_unchanged() -> None:
    name = "é" * 31  # 62 bytes
    assert fit_identifier(name) == name


def _schema(metadata: MetaData, fk_name: str) -> None:
    Table(
        "a_parent_table_with_a_rather_long_name",
        metadata,
        Column("id", String, primary_key=True),
    )
    Table(
        "a_child_table_with_an_equally_long_name",
        metadata,
        Column("id", String, primary_key=True),
        Column(
            "parent_id",
            String,
            ForeignKey("a_parent_table_with_a_rather_long_name.id", name=fk_name),
        ),
    )


def test_an_existing_sqlite_database_with_the_long_name_shows_no_drift(
    tmp_path: Path,
) -> None:
    """A SQLite database created before the rule keeps its over-63 name;
    the models now carry the fitted one. Alembic's comparison must see no
    foreign-key difference, so no migration is generated and no drift is
    reported."""
    from zephyrex.database.migrations.Migration import schema_differences

    long_name = (
        "fk_a_child_table_with_an_equally_long_name_parent_id_"
        "a_parent_table_with_a_rather_long_name"
    )
    assert len(long_name.encode()) > IDENTIFIER_MAX_BYTES
    engine = create_engine(f"sqlite:///{tmp_path / 'before.db'}")
    try:
        before = MetaData()
        _schema(before, long_name)
        before.create_all(engine)

        after = MetaData()
        _schema(after, fit_identifier(long_name))
        with engine.connect() as connection:
            found = schema_differences(connection, after, sorted(after.tables))
    finally:
        engine.dispose()
    assert found == {"blocking": [], "advisory": []}

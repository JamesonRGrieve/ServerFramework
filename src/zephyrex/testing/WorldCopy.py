# SPDX-License-Identifier: AGPL-3.0-or-later
"""Copy an extension's data as parallel worlds, for query scaling probes.

A call that reads only what it uses does the same work whether the database
holds one campaign or seven. :func:`copy_world` makes the database hold more:
each copy duplicates every row of the given tables with a new id, and every
value in a copied row that names a copied row's id (a foreign key, or a
polymorphic ``entity_id`` that declares none) is pointed at that row's copy.
Values naming anything else (the owner, the team, core records) are kept,
so the copies belong to the same people and are visible to them: the same
person with more campaigns, more systems, more characters. Rows naming rows of
their own table (a role's parent) are linked once all are in, so their order
does not matter, nor does a cycle.

Unique string columns get a per-copy suffix, whether the models declare them
unique or only the database does (a unique index a migration made). A table
whose copy still breaks a constraint, or whose key is not a single string
column, is left out and named in the result, so a probe can say what it did
not grow.

:func:`remove_world` takes the copies out again. Tests of one worker share a
database, so copies left in it are copied by the next probe, and the one after:
a few probes in a row turned hundreds of rows into millions.
"""

from __future__ import annotations

import uuid
import warnings
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from sqlalchemy import (
    String,
    Table,
    UniqueConstraint,
    bindparam,
    delete,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

_KEYS_AT_ONCE = 500


@dataclass
class WorldCopy:
    """What one :func:`copy_world` call did."""

    copies: int
    copied: Dict[str, int] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)
    # The copies' keys, by table, for remove_world.
    keys: Dict[str, List[str]] = field(default_factory=dict)


def extension_tables(metadata: Any, extension: str) -> List[Table]:
    """The tables ``extension`` defines (``Table.info["extension"]``), in
    dependency order."""
    return [
        table
        for table in metadata.sorted_tables
        if table.info.get("extension") == extension
    ]


def _string_key(table: Table) -> str | None:
    keys = list(table.primary_key.columns)
    if len(keys) != 1 or not isinstance(keys[0].type, String):
        return None
    return keys[0].name


def _own_links(table: Table) -> Set[str]:
    """The nullable columns that name a row of ``table`` itself."""
    return {
        c.name
        for c in table.columns
        if c.nullable and any(fk.column.table is table for fk in c.foreign_keys)
    }


def _insert_linked(
    engine: Engine, table: Table, key: str, rows: List[Dict[str, Any]]
) -> None:
    """Insert ``rows``, then point them at one another."""
    links = _own_links(table)
    with engine.begin() as conn:
        conn.execute(
            insert(table),
            [{n: None if n in links else v for n, v in row.items()} for row in rows],
        )
        for name in sorted(links):
            linked = [
                {"row_key": row[key], "row_link": row[name]}
                for row in rows
                if row[name] is not None
            ]
            if linked:
                conn.execute(
                    update(table)
                    .where(table.c[key] == bindparam("row_key"))
                    .values({name: bindparam("row_link")}),
                    linked,
                )


def _unique_strings(table: Table, engine: Engine) -> Set[str]:
    names = {c.name for c in table.columns if c.unique and isinstance(c.type, String)}
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            names |= {c.name for c in constraint.columns if isinstance(c.type, String)}
    for index in table.indexes:
        if index.unique:
            names |= {c.name for c in index.columns if isinstance(c.type, String)}
    # What the database holds unique beyond the models (a migration's index).
    database = inspect(engine)
    reflected: List[Sequence[Optional[str]]] = [
        index["column_names"]
        for index in database.get_indexes(table.name)
        if index.get("unique")
    ]
    reflected += [
        constraint["column_names"]
        for constraint in database.get_unique_constraints(table.name)
    ]
    for columns in reflected:
        for name in columns:
            if name is None or name not in table.columns:
                continue
            if isinstance(table.columns[name].type, String):
                names.add(name)
    return names


def copy_world(engine: Engine, tables: Sequence[Table], copies: int) -> WorldCopy:
    """Add ``copies`` copies of every row now in ``tables`` (see the module
    doc). Tables are copied in the order given; pass them in dependency
    order (:func:`extension_tables`)."""
    result = WorldCopy(copies=copies)
    if copies < 1:
        return result
    keyed = []
    for table in tables:
        key = _string_key(table)
        if key is None:
            result.skipped[table.name] = "its key is not one string column"
        else:
            keyed.append((table, key))
    with engine.connect() as conn:
        snapshot = {
            table.name: [dict(row._mapping) for row in conn.execute(select(table))]
            for table, _ in keyed
        }
    original_ids = {row[key] for table, key in keyed for row in snapshot[table.name]}
    for number in range(copies):
        suffix = f"-w{uuid.uuid4().hex[:8]}"
        new_id = {old: str(uuid.uuid4()) for old in original_ids}
        for table, key in keyed:
            rows = snapshot[table.name]
            if not rows:
                continue
            unique = _unique_strings(table, engine) - {key}
            copied: List[Dict[str, Any]] = []
            for row in rows:
                clone = {}
                for name, value in row.items():
                    if isinstance(value, str) and value in new_id:
                        value = new_id[value]
                    elif name in unique and isinstance(value, str):
                        value = value + suffix
                    clone[name] = value
                copied.append(clone)
            try:
                _insert_linked(engine, table, key, copied)
            except SQLAlchemyError as refused:
                reason = str(refused).splitlines()[0][:200]
                result.skipped.setdefault(table.name, reason)
                continue
            result.copied[table.name] = result.copied.get(table.name, 0) + len(copied)
            result.keys.setdefault(table.name, []).extend(row[key] for row in copied)
    return result


def remove_world(engine: Engine, tables: Sequence[Table], world: WorldCopy) -> None:
    """Delete the copies ``world`` made of ``tables``, given in the order they
    were copied in. A table that keeps some (another row names them) is warned
    of."""
    for table in reversed(tables):
        keys = world.keys.pop(table.name, [])
        key = _string_key(table)
        if not keys or key is None:
            continue
        parts = [
            keys[at : at + _KEYS_AT_ONCE] for at in range(0, len(keys), _KEYS_AT_ONCE)
        ]
        links = sorted(_own_links(table))
        try:
            with engine.begin() as conn:
                if links:
                    for part in parts:
                        conn.execute(
                            update(table)
                            .where(table.c[key].in_(part))
                            .values({name: None for name in links})
                        )
                for part in parts:
                    conn.execute(delete(table).where(table.c[key].in_(part)))
        except SQLAlchemyError as refused:
            reason = str(refused).splitlines()[0][:200]
            warnings.warn(
                f"{len(keys)} copied rows stay in {table.name}: {reason}", stacklevel=2
            )

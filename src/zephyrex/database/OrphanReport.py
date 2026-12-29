# SPDX-License-Identifier: AGPL-3.0-or-later
"""Orphaned records: live ones that point to a record that is gone or
soft-deleted. A report only; it changes nothing.

Every one-column foreign key of the given models whose tables the database
has is checked. A reference without a foreign key (one extension's column
pointing at another's table) names no table to look in, and isn't.
"""

from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import and_, case, false, func, inspect, select
from sqlalchemy.schema import ForeignKey, MetaData

EXAMPLES = 5


def _references(metadata: MetaData, tables: set[str]) -> List[ForeignKey]:
    found = []
    for name in sorted(tables & set(metadata.tables)):
        for key in metadata.tables[name].foreign_keys:
            constraint = key.constraint
            if constraint is None or len(constraint.columns) != 1:
                continue
            if key.target_fullname.rsplit(".", 1)[0] in tables & set(metadata.tables):
                found.append(key)
    return sorted(found, key=lambda key: (key.parent.table.name, key.parent.name))


def orphan_report(
    engine: Any, metadata: MetaData, examples: int = EXAMPLES
) -> Dict[str, Any]:
    """``checked``: how many references were read. ``orphans``: for each with
    any, the ``table`` and ``column``, the table it ``references``, how many
    live records point to one ``missing`` (no such row) or ``deleted``
    (soft-deleted), and some of their ids."""
    references = _references(metadata, set(inspect(engine).get_table_names()))
    orphans: List[Dict[str, Any]] = []
    with engine.connect() as connection:
        for key in references:
            child, target = key.parent.table, key.column.table.alias("referenced")
            referenced = target.c[key.column.name]
            missing = referenced.is_(None)
            deleted = (
                target.c.deleted_at.is_not(None)
                if "deleted_at" in target.c
                else false()
            )
            live = [key.parent.is_not(None)]
            if "deleted_at" in child.c:
                live.append(child.c.deleted_at.is_(None))
            joined = child.outerjoin(target, key.parent == referenced)
            counts = connection.execute(
                select(
                    func.coalesce(func.sum(case((missing, 1), else_=0)), 0),
                    func.coalesce(func.sum(case((deleted, 1), else_=0)), 0),
                )
                .select_from(joined)
                .where(and_(*live))
            ).one()
            if not any(counts):
                continue
            ids: List[str] = []
            if "id" in child.c:
                rows = connection.execute(
                    select(child.c.id)
                    .select_from(joined)
                    .where(and_(*live), missing | deleted)
                    .order_by(child.c.id)
                    .limit(examples)
                )
                ids = [str(row[0]) for row in rows]
            orphans.append(
                {
                    "table": child.name,
                    "column": key.parent.name,
                    "references": key.column.table.name,
                    "missing": int(counts[0]),
                    "deleted": int(counts[1]),
                    "examples": ids,
                }
            )
    return {"checked": len(references), "orphans": orphans}


__all__ = ["EXAMPLES", "orphan_report"]

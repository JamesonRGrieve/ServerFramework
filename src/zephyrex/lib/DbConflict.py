# SPDX-License-Identifier: AGPL-3.0-or-later
"""A write that a unique or primary key refuses is a conflict (409), not a
server error.

The database's own error is read for two things only: that it is a unique
or primary-key violation, and, when the driver says, which columns. Nothing
else of it (the statement, the values, the constraint's text) reaches a
client.

- SQLite: ``UNIQUE constraint failed: table.a, table.b`` (a primary key says
  the same, or ``PRIMARY KEY``); ``sqlite_errorname`` where Python has it.
- PostgreSQL: SQLSTATE 23505, the columns from its detail line
  ``Key (a, b)=(...) already exists.`` (the values are dropped).
- MySQL/MariaDB: error 1062 (and 1586); it names the key, not the columns,
  so no fields are given.

A foreign-key or not-null violation is not a conflict and is left alone.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Iterator, List, Optional

_SQLITE_UNIQUE = re.compile(
    r"(?:UNIQUE|PRIMARY KEY) constraint failed: (?P<columns>[^\n]+)", re.IGNORECASE
)
_POSTGRES_KEY = re.compile(r"Key \((?P<columns>[^)]*)\)=")
_SQLITE_UNIQUE_NAMES = {"SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"}
_POSTGRES_UNIQUE = "23505"
_MYSQL_DUPLICATE = {1062, 1586}


@dataclass
class Conflict:
    """A unique or primary-key violation, and the columns it names (empty
    when the driver does not say)."""

    fields: List[str] = field(default_factory=list)


def _chain(err: BaseException) -> Iterator[BaseException]:
    """``err``, the driver error SQLAlchemy wraps (``orig``), and their
    causes, once each."""
    seen: set = set()
    pending: List[Optional[BaseException]] = [err]
    while pending:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        orig = getattr(current, "orig", None)
        pending.extend(
            [orig if isinstance(orig, BaseException) else None, current.__cause__]
        )


def _is_integrity_error(err: BaseException) -> bool:
    return any(type(e).__name__ == "IntegrityError" for e in _chain(err))


def _columns(listed: str) -> List[str]:
    """``table.a, table.b`` or ``a, b`` as ``["a", "b"]``; an index named in
    place of columns (``index 'ix'``) gives none."""
    names = []
    for part in listed.split(","):
        part = part.strip().strip("\"'`")
        if not part or " " in part:
            return []
        names.append(part.rsplit(".", 1)[-1])
    return names


def _sqlite(err: BaseException) -> Optional[Conflict]:
    name = getattr(err, "sqlite_errorname", None)
    match = _SQLITE_UNIQUE.search(str(err.args[0]) if err.args else "")
    if match is None and name not in _SQLITE_UNIQUE_NAMES:
        return None
    return Conflict(_columns(match.group("columns")) if match else [])


def _postgres(err: BaseException) -> Optional[Conflict]:
    code = getattr(err, "sqlstate", None) or getattr(err, "pgcode", None)
    if code != _POSTGRES_UNIQUE:
        return None
    diag = getattr(err, "diag", None)
    detail = (
        getattr(diag, "message_detail", None)
        or getattr(err, "detail", None)
        or (str(err.args[0]) if err.args else "")
    )
    match = _POSTGRES_KEY.search(str(detail or ""))
    return Conflict(_columns(match.group("columns")) if match else [])


def _mysql(err: BaseException) -> Optional[Conflict]:
    code = err.args[0] if err.args else None
    if isinstance(code, int) and code in _MYSQL_DUPLICATE:
        return Conflict([])
    return None


def conflict_of(err: BaseException) -> Optional[Conflict]:
    """The unique or primary-key violation ``err`` is (or wraps), or None."""
    if not _is_integrity_error(err):
        return None
    for current in _chain(err):
        if type(current).__name__ != "IntegrityError":
            continue
        module = type(current).__module__
        if module.startswith("sqlalchemy"):
            continue
        for read in (_sqlite, _postgres, _mysql):
            found = read(current)
            if found is not None:
                return found
    return None

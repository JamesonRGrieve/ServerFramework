# SPDX-License-Identifier: AGPL-3.0-or-later
"""A write the database refuses for the caller's data is the caller's error,
not a server error.

A database integrity error is read for two things only: which rule it broke,
and the columns, when the driver says. Nothing else of it (the statement, the
values, the constraint's text) reaches a client.

Kinds:

- ``conflict``: a unique or primary key already holds the value (409).
- ``invalid_reference``: a foreign key names a row that does not exist (422).
- ``missing_field``: a NOT NULL column was given no value (422).
- ``still_referenced``: a row other rows refer to was deleted or rekeyed
  (409). PostgreSQL and MySQL say so; SQLite gives the same message as an
  invalid reference, so there it is read as one.

What each driver says:

- SQLite: ``UNIQUE``/``PRIMARY KEY constraint failed: table.a, table.b``,
  ``NOT NULL constraint failed: table.a``, ``FOREIGN KEY constraint failed``
  (no column); ``sqlite_errorname`` where Python has it.
- PostgreSQL: SQLSTATE 23505 / 23503 / 23502; the columns from the detail
  line ``Key (a, b)=(...)`` (values dropped) or ``diag.column_name``.
- MySQL/MariaDB: 1062/1586 (names a key, not columns), 1452 and 1216
  (``FOREIGN KEY (`a`)``), 1451 and 1217, 1048 (``Column 'a'``) and 1364
  (``Field 'a'``).

Anything else (a check constraint, an exclusion, an unknown driver) is not
classified and stays a server error.
"""

import re
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional

CONFLICT = "conflict"
INVALID_REFERENCE = "invalid_reference"
MISSING_FIELD = "missing_field"
STILL_REFERENCED = "still_referenced"

_SQLITE = [
    (
        CONFLICT,
        re.compile(r"(?:UNIQUE|PRIMARY KEY) constraint failed: (?P<columns>[^\n]+)"),
    ),
    (MISSING_FIELD, re.compile(r"NOT NULL constraint failed: (?P<columns>[^\n]+)")),
    (INVALID_REFERENCE, re.compile(r"FOREIGN KEY constraint failed")),
]
_SQLITE_NAMES = {
    "SQLITE_CONSTRAINT_UNIQUE": CONFLICT,
    "SQLITE_CONSTRAINT_PRIMARYKEY": CONFLICT,
    "SQLITE_CONSTRAINT_NOTNULL": MISSING_FIELD,
    "SQLITE_CONSTRAINT_FOREIGNKEY": INVALID_REFERENCE,
}
_POSTGRES_KEY = re.compile(r"Key \((?P<columns>[^)]*)\)=")
_POSTGRES_NULL_COLUMN = re.compile(r'null value in column "(?P<columns>[^"]+)"')
_MYSQL_FOREIGN_KEY = re.compile(r"FOREIGN KEY \((?P<columns>[^)]*)\)")
_MYSQL_NULL_COLUMN = re.compile(r"(?:Column|Field) '(?P<columns>[^']+)'")
_MYSQL = {
    1062: CONFLICT,
    1586: CONFLICT,
    1452: INVALID_REFERENCE,
    1216: INVALID_REFERENCE,
    1451: STILL_REFERENCED,
    1217: STILL_REFERENCED,
    1048: MISSING_FIELD,
    1364: MISSING_FIELD,
}


@dataclass
class Violation:
    """The rule a write broke (one of the kinds above) and the columns the
    driver names (empty when it does not say)."""

    kind: str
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


def _columns(listed: str) -> List[str]:
    """``table.a, table.b``, ``"a", "b"`` or ``a`` as ``["a", "b"]``; an index
    named in place of columns (``index 'ix'``) gives none."""
    names = []
    for part in listed.split(","):
        part = part.strip().strip("\"'`")
        if not part or " " in part:
            return []
        names.append(part.rsplit(".", 1)[-1].strip("\"'`"))
    return names


def _found(pattern: "re.Pattern[str]", text: str) -> List[str]:
    match = pattern.search(text)
    if match is None or "columns" not in match.groupdict():
        return []
    return _columns(match.group("columns"))


def _message(err: BaseException) -> str:
    return " ".join(str(arg) for arg in err.args)


def _sqlite(err: BaseException) -> Optional[Violation]:
    text = _message(err)
    for kind, pattern in _SQLITE:
        if pattern.search(text):
            return Violation(kind, _found(pattern, text))
    named = _SQLITE_NAMES.get(str(getattr(err, "sqlite_errorname", "")))
    return Violation(named) if named else None


def _postgres(err: BaseException) -> Optional[Violation]:
    code = getattr(err, "sqlstate", None) or getattr(err, "pgcode", None)
    diag = getattr(err, "diag", None)
    detail = str(
        getattr(diag, "message_detail", None) or getattr(err, "detail", None) or ""
    )
    if code == "23505":
        return Violation(CONFLICT, _found(_POSTGRES_KEY, detail))
    if code == "23503":
        kind = STILL_REFERENCED if "still referenced" in detail else INVALID_REFERENCE
        return Violation(kind, _found(_POSTGRES_KEY, detail))
    if code == "23502":
        column = getattr(diag, "column_name", None)
        if column:
            return Violation(MISSING_FIELD, [str(column)])
        return Violation(MISSING_FIELD, _found(_POSTGRES_NULL_COLUMN, _message(err)))
    return None


def _mysql(err: BaseException) -> Optional[Violation]:
    code = err.args[0] if err.args else None
    kind = _MYSQL.get(code) if isinstance(code, int) else None
    if kind is None:
        return None
    text = _message(err)
    if kind == INVALID_REFERENCE:
        return Violation(kind, _found(_MYSQL_FOREIGN_KEY, text))
    if kind == MISSING_FIELD:
        return Violation(kind, _found(_MYSQL_NULL_COLUMN, text))
    return Violation(kind)


_READERS: List[Callable[[BaseException], Optional[Violation]]] = [
    _postgres,
    _mysql,
    _sqlite,
]


def violation_of(err: BaseException) -> Optional[Violation]:
    """The integrity rule ``err`` (or the driver error it wraps) says a write
    broke, or None when it is no integrity error or one not classified."""
    for current in _chain(err):
        if type(current).__name__ != "IntegrityError":
            continue
        if type(current).__module__.startswith("sqlalchemy"):
            continue
        for read in _READERS:
            found = read(current)
            if found is not None:
                return found
    return None

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Catch a call that reads far more than it uses.

rpg-ai dev (2026-12-10): a dice roll listed a game system's whole traits
table and filtered it in Python once per ``@stat``, looked up person traits
one at a time inside a loop, and listed every item instance with no filter
at all. CPU, memory and IO were idle and the buffer hit rate was 99.95%; the
cost was reads. ``traits`` saw 50,863 sequential scans of the whole table,
``person_traits`` 71,321. Per call the query count was small, so the
manager's own list scalability test never saw it: what grew with unrelated
data was the rows each call read.

A :func:`query_scope` (one per HTTP request, opened by
:class:`QueryBudgetMiddleware`, and one per agent ability call) records, for
the work done in its context:

- each SELECT by its shape (the statement with IN-lists collapsed), so the
  same shape run many times in one call shows an N+1;
- the rows each framework read (``DB.list``) returned, per table;
- each statement run on the event loop's own thread (a synchronous manager
  call from an ``async def`` route or ability): while the database answers,
  every request on that worker waits (rpg-ai dev, 2026-12-14: 92 loop
  stalls, 405.9 s in all, from abilities reading through managers on the
  loop; ``QUERY_BUDGET_ON_LOOP=false`` stops reporting these);
- each manager ``list()`` with no filter, no keyword criteria and no limit:
  a whole table, whatever it holds (``QUERY_BUDGET_UNFILTERED=false`` stops
  reporting these).

At the end of the scope it checks them against the budget (settings below).
``QUERY_BUDGET_MODE`` says what a breach does: ``raise``
(:class:`QueryBudgetExceeded`, for an app's test suite), ``log`` (a warning
naming the call and the breach, the default outside production) or ``off``
(no recording at all, the default in production and staging).

Work a request hands to a task or thread that outlives it records into the
request's report until the report closes; after that it is not counted.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import re
import threading
import traceback
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.lib.Environment import env, is_production_like
from zephyrex.lib.Logging import logger

MODES = ("off", "log", "raise")

# The same SELECT shape run more than this many times in one call is an N+1.
DEFAULT_MAX_REPEATS = 25
# More rows than this read through the framework in one call.
DEFAULT_MAX_ROWS = 5000


class QueryBudgetExceeded(AssertionError):
    """A call broke its query budget (``QUERY_BUDGET_MODE=raise``)."""


def budget_mode() -> str:
    """``QUERY_BUDGET_MODE``, or its default: ``off`` in production and
    staging, ``log`` elsewhere. An unknown value counts as the default."""
    raw = (env("QUERY_BUDGET_MODE") or "").strip().lower()
    if raw in MODES:
        return raw
    return "off" if is_production_like() else "log"


def _setting(name: str, default: int) -> int:
    try:
        value = int((env(name) or "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _flag(name: str) -> bool:
    """A setting that is on unless set to false."""
    return (env(name) or "").strip().lower() not in ("false", "0", "no", "off")


@dataclass(frozen=True)
class Budget:
    """What one call may do before it is reported."""

    max_repeats: int = DEFAULT_MAX_REPEATS
    max_rows: int = DEFAULT_MAX_ROWS
    unfiltered_lists: bool = True
    loop_statements: bool = True

    @classmethod
    def from_settings(cls) -> "Budget":
        return cls(
            max_repeats=_setting("QUERY_BUDGET_MAX_REPEATS", DEFAULT_MAX_REPEATS),
            max_rows=_setting("QUERY_BUDGET_MAX_ROWS", DEFAULT_MAX_ROWS),
            unfiltered_lists=_flag("QUERY_BUDGET_UNFILTERED"),
            loop_statements=_flag("QUERY_BUDGET_ON_LOOP"),
        )


_IN_LIST = re.compile(r"\bIN\s*\((?:[^()]|\([^()]*\))*\)", re.IGNORECASE)
_SPACE = re.compile(r"\s+")


def statement_shape(statement: str) -> str:
    """The statement as a shape: whitespace collapsed and each IN-list
    reduced to ``IN (…)``, so a batch of any size is one shape."""
    return _IN_LIST.sub("IN (…)", _SPACE.sub(" ", statement).strip())


@dataclass
class QueryReport:
    """What one call did; see the module doc."""

    label: str
    selects: Counter = field(default_factory=Counter)
    statements: int = 0
    rows: int = 0
    rows_by_table: Counter = field(default_factory=Counter)
    unfiltered: Counter = field(default_factory=Counter)
    # Statements run on the event loop's own thread, by the code that ran
    # them (its first frame outside the framework's database layers).
    on_loop: Counter = field(default_factory=Counter)
    closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record_statement(self, statement: str, on_loop: Optional[str] = None) -> None:
        with self._lock:
            if self.closed:
                return
            self.statements += 1
            if on_loop is not None:
                self.on_loop[on_loop] += 1
            if statement.lstrip()[:6].upper() in ("SELECT", "WITH R", "WITH "):
                self.selects[statement_shape(statement)] += 1

    def record_read(self, table: str, rows: int) -> None:
        with self._lock:
            if self.closed:
                return
            self.rows += rows
            self.rows_by_table[table] += rows

    def record_unfiltered(self, table: str) -> None:
        with self._lock:
            if not self.closed:
                self.unfiltered[table] += 1

    def breaches(self, budget: Budget) -> List[str]:
        """Each way this call broke ``budget``, worst first, as a sentence."""
        found: List[str] = []
        if budget.loop_statements and self.on_loop:
            sites = ", ".join(
                f"{site} ({count})" for site, count in self.on_loop.most_common(3)
            )
            found.append(
                f"ran {sum(self.on_loop.values())} statement(s) on the event "
                f"loop's thread, blocking every request on this worker until "
                f"the database answered: {sites}. Run the manager call off the "
                f"loop (zephyrex.lib.OffLoop.call_off_loop or asyncio.to_thread)"
            )
        for shape, count in self.selects.most_common():
            if count <= budget.max_repeats:
                break
            found.append(
                f"the same SELECT ran {count} times (budget "
                f"{budget.max_repeats}): {shape[:300]}"
            )
        if self.rows > budget.max_rows:
            tables = ", ".join(
                f"{table} {rows}" for table, rows in self.rows_by_table.most_common(5)
            )
            found.append(
                f"read {self.rows} rows (budget {budget.max_rows}): {tables}"
            )
        if budget.unfiltered_lists:
            for table, count in self.unfiltered.most_common():
                found.append(
                    f"listed {table} with no filter and no limit "
                    f"({count} time{'s' if count != 1 else ''})"
                )
        return found

    def summary(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "statements": self.statements,
            "rows": self.rows,
            "rows_by_table": dict(self.rows_by_table),
            "max_repeats": max(self.selects.values(), default=0),
            "unfiltered": dict(self.unfiltered),
            "on_loop": dict(self.on_loop),
        }


_current: contextvars.ContextVar[Optional[QueryReport]] = contextvars.ContextVar(
    "zephyrex_query_report", default=None
)
_listening = False
_listen_lock = threading.Lock()
# Lists open collect_reports() calls append each closed report to.
_collectors: List[List[QueryReport]] = []
_collectors_lock = threading.Lock()


# Frames in these directories are the database layers a call passes
# through; the site named for an on-loop statement is the first frame
# outside them (the app's or extension's own code).
_LAYERS = tuple(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), part) + os.sep
    for part in ("database", os.path.join("logic", "AbstractLogicManager"))
) + (os.path.abspath(__file__),)


def _on_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _calling_site() -> str:
    for frame in reversed(traceback.extract_stack()[:-3]):
        name = frame.filename
        if "sqlalchemy" in name or name.startswith(_LAYERS):
            continue
        return f"{os.path.basename(name)}:{frame.lineno} {frame.name}"
    return "unknown"


def _on_execute(conn, cursor, statement, parameters, context, executemany) -> None:
    report = _current.get()
    if report is not None:
        site = _calling_site() if _on_loop_thread() else None
        report.record_statement(statement, site)


def _listen() -> None:
    """Count statements on every engine, once per process."""
    global _listening
    if _listening:
        return
    with _listen_lock:
        if not _listening:
            event.listen(Engine, "before_cursor_execute", _on_execute)
            _listening = True


def current_report() -> Optional[QueryReport]:
    return _current.get()


def record_read(table: str, rows: int) -> None:
    """A framework read returned ``rows`` rows of ``table`` (no-op outside a
    scope)."""
    report = _current.get()
    if report is not None:
        report.record_read(table, rows)


def record_unfiltered(table: str) -> None:
    """A manager listed ``table`` with no filter, criteria or limit (no-op
    outside a scope)."""
    report = _current.get()
    if report is not None:
        report.record_unfiltered(table)


@contextmanager
def collect_reports() -> Iterator[List[QueryReport]]:
    """Every report a scope closes while this is open, from any thread: for
    a test that measures requests a test client serves on its own thread,
    where the test's context never reaches."""
    collected: List[QueryReport] = []
    with _collectors_lock:
        _collectors.append(collected)
    try:
        yield collected
    finally:
        with _collectors_lock:
            _collectors.remove(collected)


def _publish(report: QueryReport) -> None:
    with _collectors_lock:
        for collected in _collectors:
            collected.append(report)


@contextmanager
def query_scope(
    label: str,
    budget: Optional[Budget] = None,
    mode: Optional[str] = None,
) -> Iterator[Optional[QueryReport]]:
    """Record the queries run in this context as one call named ``label``,
    and check them against ``budget`` (the settings' by default) at the end.

    ``mode`` defaults to :func:`budget_mode`; ``off`` records nothing and
    yields None. A scope inside another records on its own; the outer one
    does not see its work."""
    mode = mode if mode in MODES else budget_mode()
    if mode == "off":
        yield None
        return
    _listen()
    report = QueryReport(label=label)
    token = _current.set(report)
    try:
        yield report
    finally:
        _current.reset(token)
        with report._lock:
            report.closed = True
        _publish(report)
    breaches = report.breaches(budget or Budget.from_settings())
    if not breaches:
        return
    message = f"{label} broke its query budget: " + "; ".join(breaches)
    if mode == "raise":
        raise QueryBudgetExceeded(message)
    logger.warning(message)


class QueryBudgetMiddleware:
    """ASGI middleware: one :func:`query_scope` per HTTP request, named by
    its method and path."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or budget_mode() == "off":
            await self.app(scope, receive, send)
            return
        label = f"{scope.get('method', '')} {scope.get('path', '')}".strip()
        with query_scope(label):
            await self.app(scope, receive, send)

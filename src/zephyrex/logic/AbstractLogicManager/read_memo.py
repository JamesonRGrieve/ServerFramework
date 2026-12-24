# SPDX-License-Identifier: AGPL-3.0-or-later
"""``read_memo()``: a block in which a manager's ``get`` of the same record,
by the same requester with the same ``include`` and ``fields``, reads the
database once.

The framework never opens one. A caller that reads the same records several
times in one piece of work (rpg-ai's ``prepare()`` and prompt builds) opens it
around that work and closes it before anything slow::

    with read_memo() as memo:
        prepare()
    logger.debug("%s hits, %s misses", memo.hits, memo.misses)

A block opened inside an open one joins it. A thread the block's context was
copied into (``call_off_loop``) shares it; two threads that miss together may
both read. Any statement that may write (anything but a read; a ``WITH`` that
changes nothing is a read), on any engine and from any context the block's
context reaches, forgets every answer: a write to one table can change what
another table's ``get`` returns (its access rules, its included
relationships), so the block keeps nothing across one. Answers are handed out
as copies, so a caller changing one changes nothing for the next.

A write made where the block's context does not reach (another request, a
task started without it) is not seen: the block holds what it read until it
closes, as a caller holding the records itself would.
"""

import copy
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Hashable, Iterator, Optional, Tuple, cast

from sqlalchemy import event
from sqlalchemy.engine import Engine

#: Statements that read only. Anything else (a write, DDL, a ``ROLLBACK TO
#: SAVEPOINT`` undoing one) forgets every answer.
_READS = re.compile(
    r"^\s*(?:SELECT|SAVEPOINT|RELEASE|SHOW|EXPLAIN|PRAGMA|BEGIN)\b", re.IGNORECASE
)
#: A ``WITH`` reads too (every permission-filtered read carries the
#: accessible-teams CTE) unless it changes something. ``FOR UPDATE`` matches
#: and forgets: safe, if needless.
_WITH = re.compile(r"^\s*WITH\b", re.IGNORECASE)
_CHANGES = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\b", re.IGNORECASE
)


def may_write(statement: str) -> bool:
    """Whether ``statement`` may change what a ``get`` answers."""
    if _READS.match(statement):
        return False
    return not (_WITH.match(statement) and not _CHANGES.search(statement))


class ReadMemo:
    """One block's answers, and how often it answered (``hits``) or read
    (``misses``)."""

    def __init__(self) -> None:
        self.open = True
        self.wrote = False
        self.hits = 0
        self.misses = 0
        self._answers: Dict[Hashable, Any] = {}
        self._lock = threading.Lock()

    def answer(self, key: Hashable) -> Optional[Any]:
        """A copy of the answer kept under ``key``, or None."""
        with self._lock:
            kept = self._answers.get(key)
            if kept is None:
                self.misses += 1
                return None
            self.hits += 1
        return _copied(kept)

    def keep(self, key: Hashable, answer: Any) -> None:
        kept = _copied(answer)
        with self._lock:
            if self.open:
                self._answers[key] = kept

    def forget(self) -> None:
        with self._lock:
            self._answers = {}


def _copied(answer: Any) -> Any:
    model_copy = getattr(answer, "model_copy", None)
    if callable(model_copy):
        return model_copy(deep=True)
    return copy.deepcopy(answer)


_memo: ContextVar[Optional[ReadMemo]] = ContextVar("zephyrex_read_memo", default=None)
_listening = False
_listen_lock = threading.Lock()


def current_read_memo() -> Optional[ReadMemo]:
    """The open block this context is in, or None."""
    memo = _memo.get()
    return memo if memo is not None and memo.open else None


def _on_execute(conn, cursor, statement, parameters, context, executemany) -> None:
    memo = _memo.get()
    if memo is not None and may_write(statement):
        memo.forget()
        memo.wrote = True


def _on_end(conn) -> None:
    """A commit or rollback after a write: forget what was read since it, in
    the write's own transaction."""
    memo = _memo.get()
    if memo is not None and memo.wrote:
        memo.forget()
        memo.wrote = False


def _listen() -> None:
    """Watch every engine for writes, once per process."""
    global _listening
    if _listening:
        return
    with _listen_lock:
        if not _listening:
            event.listen(Engine, "after_cursor_execute", _on_execute)
            event.listen(Engine, "commit", _on_end)
            event.listen(Engine, "rollback", _on_end)
            _listening = True


@contextmanager
def read_memo() -> Iterator[ReadMemo]:
    """Open a block in which a repeated ``get`` reads once (see the module)."""
    outer = current_read_memo()
    if outer is not None:
        yield outer
        return
    _listen()
    memo = ReadMemo()
    token = _memo.set(memo)
    try:
        yield memo
    finally:
        memo.open = False
        memo.forget()
        _memo.reset(token)


def memo_key(
    manager: Any, requester_id: str, include: Any, fields: Any, kwargs: Dict[str, Any]
) -> Optional[Tuple[Hashable, ...]]:
    """The key a ``get`` is kept under, or None when its arguments cannot
    make one (an unhashable filter)."""
    key = (
        type(manager),
        id(manager.model_registry),
        requester_id,
        _frozen(include),
        _frozen(fields),
        tuple(
            sorted(
                ((k, v) for k, v in kwargs.items() if k != "hook_processed"),
                key=lambda item: item[0],
            )
        ),
    )
    try:
        hash(key)
    except TypeError:
        return None
    return cast(Tuple[Hashable, ...], key)


def _frozen(value: Any) -> Any:
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(sorted(str(v) for v in value))
    return value

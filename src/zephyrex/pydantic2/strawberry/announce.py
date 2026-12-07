# SPDX-License-Identifier: AGPL-3.0-or-later
"""Subscription events, published when the write they announce commits.

The GraphQL mutation resolvers once published after the manager call
returned. A write made inside ``DatabaseManager.rollback_scope`` (a dry run)
then announced a row that never existed, and a write made any other way (a
REST call, a manager in a job) announced nothing.

Now SQLAlchemy's session events drive it. Each flush records what it wrote
to a subscribable table (``created``, ``updated``, ``deleted``; setting
``deleted_at`` is a deletion) against the transaction it ran in. A savepoint
that commits hands its events to its parent; one that rolls back drops them;
the root transaction's commit publishes them, and its rollback drops them. A
session inside a rollback scope publishes nothing: its commit only releases
a savepoint of the scope's transaction, which is rolled back.

Only ORM unit-of-work writes are seen: bulk statements and Core
``insert``/``update``/``delete`` are not announced. Only the tables of
managers that GraphQL serves subscriptions for are announced
(:func:`announce_table`).
"""

from __future__ import annotations

import json
import weakref
from typing import Any, Dict, List, MutableMapping, Optional, Tuple

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session, SessionTransaction

from zephyrex.lib.Logging import logger

# table name -> the channel base its manager's subscriptions listen on
_channels: Dict[str, str] = {}

# One transaction's events, keyed by (channel base, id) so a row written
# twice in one transaction is announced once: created then updated is
# created, anything then deleted is deleted, created then deleted is nothing.
_Pending = Dict[Tuple[str, str], str]
_pending: "weakref.WeakKeyDictionary[SessionTransaction, _Pending]" = (
    weakref.WeakKeyDictionary()
)
_committed: "weakref.WeakSet[SessionTransaction]" = weakref.WeakSet()


def announce_table(table_name: str, channel_base: str) -> None:
    """Announce writes to ``table_name`` on ``{channel_base}_{action}``."""
    _channels[table_name] = channel_base


def event_message(action: str, entity_id: Any) -> str:
    """The body of one event: the action and the row's id only; each
    subscriber re-reads the row as itself."""
    return json.dumps({"action": action, "id": entity_id})


def _merge(into: _Pending, key: Tuple[str, str], action: str) -> None:
    before = into.get(key)
    if before is None:
        into[key] = action
    elif action == "deleted":
        if before == "created":
            del into[key]
        else:
            into[key] = "deleted"
    # created/updated followed by updated keeps the first


def _channel_of(instance: Any) -> Optional[str]:
    table = getattr(type(instance), "__tablename__", None)
    return _channels.get(table) if table else None


def _row_id(instance: Any) -> Optional[str]:
    identity = inspect(instance).identity
    if identity and len(identity) == 1:
        return str(identity[0])
    value = getattr(instance, "id", None)
    return None if value is None else str(value)


def _soft_deleted(instance: Any) -> bool:
    attrs = inspect(instance).attrs
    if "deleted_at" not in attrs.keys():
        return False
    history = attrs["deleted_at"].history
    return bool(history.added) and history.added[0] is not None


def _innermost(session: Session) -> Optional[SessionTransaction]:
    return session.get_nested_transaction() or session.get_transaction()


def _in_rollback_scope(session: Session) -> bool:
    # PENDING SF Data's landing: until DatabaseManager marks a scope's
    # sessions with ROLLBACK_SCOPE_INFO, none is recognised (and the
    # rolled-back-write test fails). Becomes a plain import once it lands.
    from zephyrex.database import DatabaseManager as module

    marker = getattr(module, "ROLLBACK_SCOPE_INFO", None)
    return marker is not None and bool(session.info.get(marker))


@event.listens_for(Session, "after_flush")
def _collect(session: Session, flush_context: Any) -> None:
    if not _channels or _in_rollback_scope(session):
        return
    transaction = _innermost(session)
    if transaction is None:
        return
    found: List[Tuple[Any, str]] = [(obj, "created") for obj in session.new]
    found += [(obj, "deleted") for obj in session.deleted]
    for obj in session.dirty:
        if session.is_modified(obj, include_collections=False):
            found.append((obj, "deleted" if _soft_deleted(obj) else "updated"))
    for obj, action in found:
        channel = _channel_of(obj)
        if channel is None:
            continue
        row_id = _row_id(obj)
        if row_id is None:
            continue
        _merge(_pending.setdefault(transaction, {}), (channel, row_id), action)


@event.listens_for(Session, "after_commit")
def _mark_committed(session: Session) -> None:
    # The transaction committing is still the session's current one here;
    # it ends (after_transaction_end) right after.
    transaction = session._transaction
    if transaction is not None:
        _committed.add(transaction)


@event.listens_for(Session, "after_transaction_end")
def _settle(session: Session, transaction: SessionTransaction) -> None:
    events = _pending.pop(transaction, None)
    committed = transaction in _committed
    _committed.discard(transaction)
    if not events or not committed:
        return
    parent = transaction.parent
    if parent is not None:
        # A savepoint released: its writes stand or fall with its parent.
        into = _pending.setdefault(parent, {})
        for key, action in events.items():
            _merge(into, key, action)
        return
    _publish(events)


def _publish(events: MutableMapping[Tuple[str, str], str]) -> None:
    from zephyrex.pydantic2.strawberry.bus import subscription_bus

    bus = subscription_bus()
    for (channel, row_id), action in events.items():
        try:
            bus.publish_soon(f"{channel}_{action}", event_message(action, row_id))
        except Exception as error:  # an event is never worth a failed write
            logger.log("SQL", f"Failed to announce a {action} event: {error}")

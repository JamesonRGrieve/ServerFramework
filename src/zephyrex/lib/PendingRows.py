# SPDX-License-Identifier: AGPL-3.0-or-later
"""One-time pending rows: claimed once, swept once lapsed.

Sign-in flows park a short-lived row between two requests: an OAuth
``state``, a SAML AuthnRequest ticket, a WebAuthn ceremony, an
authorization code. Each must be spent at most once, even when two
requests race for it, and each must be forgotten once it lapses. Every
flow carried its own copy of both halves; they live here.

- ``claim_once`` stamps a row's spent column with the current time in one
  conditional statement (``WHERE id = ? AND <column> IS NULL AND deleted_at
  IS NULL``): of concurrent claims exactly one is told it won.
- ``register_lapsed_rows`` names a model whose rows lapse at an expiry
  column; ``sweep_if_due`` deletes every registered model's lapsed rows,
  at most once per ``SWEEP_INTERVAL`` in each process. A flow calls it
  where it parks a row, instead of purging on every request: a lapsed row
  is refused by its expiry whether or not it has been swept yet.
"""

import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import delete, update

from zephyrex.lib.DateTimeUtils import utc_now
from zephyrex.lib.Logging import logger

SWEEP_INTERVAL = timedelta(minutes=1)

# Model name -> (model, the column its rows lapse at).
_LAPSING: Dict[str, Tuple[Any, str]] = {}
# id(model_registry) -> when this process last swept it.
_LAST_SWEEP: Dict[int, datetime] = {}
_LOCK = threading.Lock()


def claim_once(
    model_registry: Any,
    table: Any,
    row_id: Any,
    column: str,
    now: Optional[datetime] = None,
) -> bool:
    """Stamp ``column`` of live row ``row_id`` in ``table`` with now, if it
    is still unset; whether this call is the one that did."""
    stamp = getattr(table, column)
    session = model_registry.DB.session()
    try:
        claimed: int = session.execute(
            update(table)
            .where(table.id == row_id, stamp.is_(None), table.deleted_at.is_(None))
            .values({column: now or utc_now()})
        ).rowcount
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return claimed == 1


def register_lapsed_rows(model: Any, expires_column: str = "expires_at") -> Any:
    """Sweep ``model``'s rows once ``expires_column`` has passed. Returns
    ``model``, so a module may register as it defines."""
    with _LOCK:
        _LAPSING[model.__name__] = (model, expires_column)
    return model


def sweep_lapsed(model_registry: Any, now: Optional[datetime] = None) -> int:
    """Delete every registered model's lapsed rows that ``model_registry``
    holds a table for; how many were deleted."""
    with _LOCK:
        lapsing = list(_LAPSING.values())
    bound = set(getattr(model_registry, "bound_models", ()) or ())
    cutoff = now or utc_now()
    removed = 0
    session = model_registry.DB.session()
    try:
        for model, column in lapsing:
            if model not in bound:
                continue
            table = model.DB(model_registry.DB.manager.Base)
            expires = getattr(table, column)
            # Compared as the column stores it: a naive column holds UTC.
            bound_cutoff = (
                cutoff
                if getattr(expires.type, "timezone", False)
                else cutoff.replace(tzinfo=None)
            )
            removed += session.execute(
                delete(table).where(expires < bound_cutoff)
            ).rowcount
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return removed


def sweep_if_due(model_registry: Any, now: Optional[datetime] = None) -> None:
    """``sweep_lapsed`` at most once per SWEEP_INTERVAL for this registry in
    this process. A failed sweep is logged, never raised: it is
    housekeeping, and the row being parked does not depend on it."""
    moment = now or utc_now()
    key = id(model_registry)
    with _LOCK:
        last = _LAST_SWEEP.get(key)
        if last is not None and moment - last < SWEEP_INTERVAL:
            return
        _LAST_SWEEP[key] = moment
    try:
        sweep_lapsed(model_registry, moment)
    except Exception as exc:
        logger.warning("PendingRows: sweeping lapsed rows failed: %s", exc)


def reset_sweeps() -> None:
    """Forget when each registry was last swept (tests)."""
    with _LOCK:
        _LAST_SWEEP.clear()

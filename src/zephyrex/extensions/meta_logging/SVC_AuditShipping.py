# SPDX-License-Identifier: AGPL-3.0-or-later
"""The worker that sends waiting audit entries to InfluxDB.

Every :data:`TICK_SECONDS`, in one worker of the server, it runs
``ship_entries``. When InfluxDB is away the entries wait in ``audit_logs`` and
the next tick tries again; nothing is given up on. An entry InfluxDB refuses
for what it holds is tried again when the server next starts.
"""

import asyncio
from typing import Any, ClassVar, Set

from zephyrex.extensions.meta_logging.InfluxAuditStore import ship_entries
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractService import AbstractService

SERVICE_ID = "audit_shipping"
TICK_SECONDS = 5


class AuditShippingService(AbstractService):
    """Moves the audit log to InfluxDB, where the app has one set up."""

    once_per_server: ClassVar[bool] = True

    def __init__(
        self,
        requester_id: str,
        model_registry: Any,
        interval_seconds: int = TICK_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            interval_seconds=interval_seconds,
            service_id=SERVICE_ID,
            **kwargs,
        )
        self.model_registry = model_registry
        self._refused: Set[str] = set()

    async def update(self) -> None:
        try:
            await asyncio.to_thread(ship_entries, self.model_registry, self._refused)
        except Exception as exc:  # InfluxDB or the database is away: next tick
            logger.warning(
                "meta_logging: audit entries wait, InfluxDB did not take them "
                "(%s: %s)",
                type(exc).__name__,
                exc,
            )

# SPDX-License-Identifier: AGPL-3.0-or-later
"""The worker that starts queued model downloads (see ``BLL_Local_AI``):
every :data:`TICK_SECONDS`, in one worker of the server."""

import asyncio
from typing import Any, ClassVar

from zephyrex.extensions.local_ai.BLL_Local_AI import start_due
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractService import AbstractService

SERVICE_ID = "model_downloads"
TICK_SECONDS = 5


class ModelDownloadService(AbstractService):
    """Starts the downloads there is room for, the highest priority first."""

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

    async def update(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            await asyncio.to_thread(start_due, self.model_registry, loop)
        except Exception as exc:  # the database is away: the next tick asks again
            logger.warning(
                "local_ai: queued downloads wait (%s: %s)", type(exc).__name__, exc
            )

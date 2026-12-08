# SPDX-License-Identifier: AGPL-3.0-or-later
"""How an engine (an agent's turn, a chain's run) reaches its managers.

Both act for a requester on the records the requester may see, and as ROOT
on their own bookkeeping (a turn's instance, a run's row). This is the one
place that says how."""

from typing import Any

from zephyrex.lib.Environment import env


class ManagerAccess:
    """For a class holding ``model_registry``."""

    model_registry: Any

    def _as(self, manager_class: Any, requester_id: str) -> Any:
        """``manager_class`` acting for ``requester_id``."""
        return manager_class(
            requester_id=requester_id, model_registry=self.model_registry
        )

    def _bookkeeping(self, manager_class: Any) -> Any:
        """``manager_class`` acting as ROOT, for the engine's own records."""
        return self._as(manager_class, env("ROOT_ID"))

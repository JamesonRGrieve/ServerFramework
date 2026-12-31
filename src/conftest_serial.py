# SPDX-License-Identifier: AGPL-3.0-or-later
"""xdist scheduler plugin: distribute by class scope, run efficiency last.

Uses LoadScopeScheduling (--dist loadscope) so each TestClass can land
on a different worker — breaking up 2600-test files that bottleneck
loadfile scheduling. Efficiency tests are held back until all other
scopes complete, then run on one worker with the others idle.

xdist shuts a worker down when it asks for work and the queue is empty, and
ends the session once no worker has two tests left. Held tests are in
neither, so they were dropped without a word in every run that had other
tests too. Here the last worker standing is kept until the others are done,
and gets them.
"""

from __future__ import annotations

from typing import Any

import pytest
from xdist.scheduler.loadscope import LoadScopeScheduling

SERIAL_SCOPE = "__serial_last__"


class SerialLastScheduler(LoadScopeScheduling):

    def __init__(self, config, log):
        super().__init__(config, log)
        self._serial_held: dict[str, bool] = {}

    def _split_scope(self, nodeid: str) -> str:
        if "Efficiency_test" in nodeid:
            return SERIAL_SCOPE
        return super()._split_scope(nodeid)

    @property
    def tests_finished(self) -> bool:
        return not self._serial_held and super().tests_finished

    @property
    def has_pending(self) -> bool:
        return bool(self._serial_held) or super().has_pending

    def schedule(self) -> None:
        assert self.collection_is_completed

        if self.collection is not None:
            super().schedule()
            return

        if not self._check_nodes_have_same_collection():
            self.log("**Different tests collected, aborting run**")
            return

        self.collection = list(next(iter(self.registered_collections.values())))
        if not self.collection:
            return

        parallel: dict[str, dict[str, bool]] = {}

        for nodeid in self.collection:
            scope = self._split_scope(nodeid)
            if scope == SERIAL_SCOPE:
                self._serial_held[nodeid] = False
            else:
                parallel.setdefault(scope, {})[nodeid] = False

        for scope, nodeids in sorted(parallel.items(), key=lambda x: -len(x[1])):
            self.workqueue[scope] = nodeids

        # Twice: a worker runs a test only once it knows the next one, so a
        # first unit of a single test would wait for ever.
        for _ in range(2):
            for node in self.nodes:
                self._reschedule(node)

    def _reschedule(self, node: Any) -> None:
        if self.workqueue or not self._serial_held:
            super()._reschedule(node)
            return
        if node.shutting_down or node not in self.registered_collections:
            return
        if any(n is not node and not n.shutting_down for n in self.nodes):
            # It finishes what it has; one of the others gets the held tests.
            node.shutdown()
        self._release_held()

    def mark_test_complete(
        self, node: Any, item_index: int, duration: float = 0
    ) -> None:
        super().mark_test_complete(node, item_index, duration)
        self._release_held()

    def remove_node(self, node: Any) -> str | None:
        crashed = super().remove_node(node)
        self._release_held()
        return crashed

    def _release_held(self) -> None:
        """Give the held tests to the one worker still open, once it is on
        its last test (which it keeps until it knows the next) and the
        others have none left."""
        if not self._serial_held or self.workqueue:
            return
        still_open = [n for n in self.nodes if not n.shutting_down]
        if len(still_open) != 1:
            return
        last = still_open[0]
        if last not in self.registered_collections:
            return
        for node, workload in self.assigned_work.items():
            if self._pending_of(workload) > (1 if node is last else 0):
                return
        self.workqueue[SERIAL_SCOPE] = self._serial_held
        self._serial_held = {}
        self._assign_work_unit(last)
        # Nothing comes after these: without this, the last one would wait.
        super()._reschedule(last)


@pytest.hookimpl(trylast=True)
def pytest_xdist_make_scheduler(config, log):
    return SerialLastScheduler(config, log)

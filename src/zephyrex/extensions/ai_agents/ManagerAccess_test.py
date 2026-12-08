# SPDX-License-Identifier: AGPL-3.0-or-later
"""How a turn and a chain run reach their managers: one helper, not two.

AgentTurnExecutor and ChainEngine each defined the same ``_as`` (a manager
acting for a given requester, on the engine's registry) and
``_bookkeeping`` (that manager acting as ROOT, for the engine's own
records), so a change to one would drift from the other. The first two
tests pin the behaviour at both call sites; the last requires both to
take it from one place."""

from typing import Any

import pytest

from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_chains.ChainEngine import ChainEngine
from zephyrex.lib.Environment import env

ENGINES = [AgentTurnExecutor, ChainEngine]


class Recorder:
    def __init__(self, requester_id: str, model_registry: Any) -> None:
        self.requester_id = requester_id
        self.model_registry = model_registry


def engine(engine_class: type) -> Any:
    made = engine_class.__new__(engine_class)
    made.model_registry = object()
    return made


@pytest.mark.parametrize("engine_class", ENGINES)
def test_a_manager_acts_for_the_requester_given(engine_class):
    made = engine(engine_class)
    manager = made._as(Recorder, "someone")
    assert isinstance(manager, Recorder)
    assert manager.requester_id == "someone"
    assert manager.model_registry is made.model_registry


@pytest.mark.parametrize("engine_class", ENGINES)
def test_bookkeeping_acts_as_root(engine_class):
    made = engine(engine_class)
    manager = made._bookkeeping(Recorder)
    assert manager.requester_id == env("ROOT_ID")
    assert manager.model_registry is made.model_registry


def test_both_take_it_from_one_place():
    from zephyrex.extensions.ai_agents.ManagerAccess import ManagerAccess

    for engine_class in ENGINES:
        assert issubclass(engine_class, ManagerAccess)
        assert "_as" not in vars(engine_class)
        assert "_bookkeeping" not in vars(engine_class)

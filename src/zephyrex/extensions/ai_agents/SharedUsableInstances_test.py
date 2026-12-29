# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AI section resolves "an instance this user may use now" through
extensions/ai UsableInstances, not by hand, and keeps only its own rules:

- a fine-tuning account must be of a fine-tuning provider, and is refused
  as "not a fine-tuning account" otherwise;
- an agent's pinned instance must also be allowed the ability by the
  agent's restrictions;
- the local models listed are those of the extension's local providers.

The shared rule itself (visibility, live rows, enabled, use access, the
provider offering the ability) is tested where it lives."""

import inspect
from functools import partial
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.ai_agents import AgentTurnExecutor as executor_module
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_tuning import BLL_AI_Tuning as tuning_module
from zephyrex.extensions.ai_tuning.BLL_AI_Tuning import TuningJobManager
from zephyrex.extensions.ai_tuning.EXT_AI_Tuning import EXT_AI_Tuning
from zephyrex.extensions.ai_tuning.TuningProvider import AbstractTuningProvider
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.extensions.local_ai import LocalAI as local_module
from zephyrex.extensions.local_ai.LocalAI import AbstractLocalAIExtension


def instance(id: str) -> Any:
    return SimpleNamespace(id=id, name=f"model {id}")


class TestTuningAccounts:
    class Jobs(TuningJobManager):
        @property
        def requester(self) -> Any:
            return SimpleNamespace(id="user-1")

        @requester.setter
        def requester(self, value: Any) -> None:
            pass

    @pytest.fixture
    def jobs(self) -> Any:
        found = self.Jobs.__new__(self.Jobs)
        found.model_registry = "registry"
        return found

    def test_only_fine_tuning_providers_are_offered(self, jobs, monkeypatch):
        asked: List[Dict[str, Any]] = []

        def usable(registry, requester, id, **rules):
            asked.append({"args": (registry, requester, id), **rules})
            return "provider", "instance"

        monkeypatch.setattr(tuning_module, "usable_instance", usable)
        assert jobs.account("acct-1", spend=True) == ("provider", "instance")
        (call,) = asked
        assert call["args"] == ("registry", "user-1", "acct-1")
        assert call["spend"] is True
        assert call["providers"] == [
            provider
            for provider in EXT_AI_Tuning.providers
            if issubclass(provider, AbstractTuningProvider)
        ]

    def test_another_account_is_not_a_fine_tuning_one(self, jobs, monkeypatch):
        def usable(registry, requester, id, **rules):
            raise InvalidInputExternalError(f"{id} is not a usable account")

        monkeypatch.setattr(tuning_module, "usable_instance", usable)
        with pytest.raises(InvalidInputExternalError) as refused:
            jobs.account("acct-1")
        assert str(refused.value) == "acct-1 is not a fine-tuning account"

    def test_other_refusals_are_the_shared_ones(self, jobs, monkeypatch):
        def usable(registry, requester, id, **rules):
            raise InvalidInputExternalError("This account is disabled")

        monkeypatch.setattr(tuning_module, "usable_instance", usable)
        with pytest.raises(InvalidInputExternalError, match="disabled"):
            jobs.account("acct-1")


def test_a_pinned_instance_must_also_be_allowed_the_ability(monkeypatch):
    runner = AgentTurnExecutor(model_registry="registry", requester_id="user-1")
    restrictions = SimpleNamespace(
        allowed=lambda agent_id: {"b": {"other ability"}, "c": {"chat ability"}}
    )
    monkeypatch.setattr(runner, "_as", lambda manager, acting: restrictions)
    monkeypatch.setattr(
        executor_module, "catalog_ability_ids", lambda r, e, n: {"chat ability"}
    )
    asked: List[Any] = []

    def usable(registry, requester, ids, **rules):
        asked.append((registry, requester, list(ids), rules))
        return [("provider", instance(id)) for id in ids]

    monkeypatch.setattr(executor_module, "usable_instances", usable)
    found = runner._usable_pinned(
        SimpleNamespace(id="agent-1"), "owner-1", ["a", "b", "c"], "chat"
    )
    # a is unrestricted; b is restricted to another ability; c allows it.
    assert found == ["a", "c"]
    assert asked == [("registry", "owner-1", ["a", "b", "c"], {"capability": "chat"})]


def test_the_local_models_listed_are_the_usable_ones(monkeypatch):
    class Local:
        @classmethod
        def describe(cls, found: Any) -> Dict[str, Any]:
            if found.id == "c":
                raise InvalidInputExternalError("not configured")
            return {"id": found.id, "downloaded": False}

    class Remote:
        pass

    monkeypatch.setattr(local_module, "AbstractLocalAIProvider", Local)
    entries = [{"id": id, "name": id, "provider": "local"} for id in "abc"]
    # The extension as list_local_models reads it (a stand-in, not a new
    # subclass: subclasses register their abilities).
    extension = SimpleNamespace(
        root=SimpleNamespace(model_registry="registry"),
        providers=[Local, Remote],
        instances_of=lambda requester_id: entries,
    )
    for helper in ("_local_providers", "_visible_models"):
        function = AbstractLocalAIExtension.__dict__[helper].__func__
        setattr(extension, helper, partial(function, extension))
    asked: List[Any] = []

    def usable(registry, requester, ids, **rules):
        asked.append((registry, requester, list(ids), rules))
        return [(Local, instance("a")), (Local, instance("c"))]

    monkeypatch.setattr(local_module, "usable_instances", usable)
    listing = inspect.unwrap(
        AbstractLocalAIExtension.__dict__["list_local_models"].__func__
    )
    assert listing(extension, "user-1") == [
        {"id": "a", "downloaded": False},
        {"id": "c", "name": "c", "provider": "local", "error": "not configured"},
    ]
    assert asked == [("registry", "user-1", ["a", "b", "c"], {"providers": [Local]})]

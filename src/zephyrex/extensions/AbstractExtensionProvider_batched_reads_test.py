# SPDX-License-Identifier: AGPL-3.0-or-later
"""An extension's instance listing and the AI usage report read in a fixed
number of queries, however many providers and instances there are: not one
query (or two) per provider or per instance."""

import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderInstanceUsageManager,
    ProviderInstanceUsageModel,
    ProviderManager,
    ProviderModel,
)

PROVIDERS = 4
INSTANCES_EACH = 3


def unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def as_root(manager_class: Any, model_registry: Any) -> Any:
    return manager_class(model_registry=model_registry, requester_id=env("ROOT_ID"))


class Probe:
    """A provider class of the AI extension's for the test's own Provider
    row; it offers nothing and is never called."""

    name = ""
    _abilities: frozenset = frozenset()


@contextmanager
def selects(registry: Any, model: Any) -> Iterator[List[str]]:
    """The SELECTs from ``model``'s table while it is open."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    table = model.DB(registry.DB.manager.Base).__tablename__.lower()
    seen: List[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        lowered = statement.lower().lstrip()
        if lowered.startswith("select") and f"from {table}" in lowered:
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)


@pytest.fixture
def probes(monkeypatch, model_registry) -> Dict[str, Any]:
    """Several Provider rows of EXT_AI's, standing alone as its providers,
    each with several root instances that have used tokens."""
    classes = []
    instances: Dict[str, str] = {}
    usages = as_root(ProviderInstanceUsageManager, model_registry)
    for _ in range(PROVIDERS):
        name = unique("probe_")
        classes.append(type("PRV_Probe", (Probe,), {"name": name}))
        provider = as_root(ProviderManager, model_registry).create(name=name)
        for _ in range(INSTANCES_EACH):
            instance = as_root(ProviderInstanceManager, model_registry).create(
                name=unique("probe_instance_"), provider_id=provider.id
            )
            instances[str(instance.id)] = name
            usages.create(provider_instance_id=instance.id, key="input_tokens", value=5)
            usages.create(
                provider_instance_id=instance.id, key="output_tokens", value=2
            )
    monkeypatch.setattr(EXT_AI, "providers", classes)
    return instances


class TestReadsAreBatched(ExtensionServerMixin):
    extension_class = EXT_AI

    def test_instances_of_reads_providers_and_instances_once(
        self, probes, model_registry
    ):
        with (
            selects(model_registry, ProviderModel) as providers,
            selects(model_registry, ProviderInstanceModel) as instances,
        ):
            listed = EXT_AI.instances_of()
        assert {entry["id"]: entry["provider"] for entry in listed} == probes
        assert len(providers) == 1
        assert len(instances) == 1

    def test_instances_keep_the_providers_order(self, probes):
        order = [provider.name for provider in EXT_AI.providers]
        listed = [entry["provider"] for entry in EXT_AI.instances_of()]
        assert listed == sorted(listed, key=order.index)

    async def test_ai_usage_reads_usage_once(self, probes, model_registry):
        with selects(model_registry, ProviderInstanceUsageModel) as reads:
            usage = await EXT_AI.ai_usage()
        assert {entry["id"] for entry in usage} == set(probes)
        for entry in usage:
            assert (entry["input_tokens"], entry["output_tokens"]) == (5, 2)
        assert len(reads) == 1

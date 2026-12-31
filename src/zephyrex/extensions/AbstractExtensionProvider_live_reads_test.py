# SPDX-License-Identifier: AGPL-3.0-or-later
"""A ROOT read that picks or allows something counts live rows only.

A lookup as ROOT also returns soft-deleted rows. Where the providers code
read as ROOT to choose what serves a call, or to allow a create, a deleted
row still counted:

- the extension's root rotation, looked up by name;
- the Provider row behind an instance (``provider_class_for``);
- the instances a rotation over named providers runs on, and those
  providers (``rotate_among`` without a user);
- the providers whose instances a user's chain, ``rotate_on_instance`` and
  ``instances_of`` take;
- the provider, extension, provider extension and ability a create links to.

Each probe below uses its own provider, extension or rotation rows (never a
shared one, which other tests on the worker's database use), deletes one,
and checks that it no longer counts."""

import threading
import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Extensions import AbilityManager, ExtensionManager
from zephyrex.logic.BLL_Providers import (
    ProviderExtensionAbilityManager,
    ProviderExtensionManager,
    ProviderInstanceManager,
    ProviderManager,
    RotationManager,
    RotationProviderInstanceManager,
    root_rotation_name,
)


def unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def as_root(manager_class: Any, model_registry: Any, **kwargs: Any) -> Any:
    return manager_class(
        model_registry=model_registry, requester_id=env("ROOT_ID"), **kwargs
    )


class Probe:
    """A provider class of the AI extension's for the test's own Provider
    row; it offers nothing and is never called."""

    name = ""
    _abilities: frozenset = frozenset()


@pytest.fixture
def probe(monkeypatch, model_registry) -> Dict[str, Any]:
    """A Provider row and a provider class of EXT_AI's for it, with two
    root instances of it."""
    name = unique("probe_")
    provider_class = type("PRV_Probe", (Probe,), {"name": name})
    monkeypatch.setattr(EXT_AI, "providers", [*EXT_AI.providers, provider_class])
    provider = as_root(ProviderManager, model_registry).create(name=name)
    instances = as_root(ProviderInstanceManager, model_registry)
    made = [
        instances.create(name=unique("probe_instance_"), provider_id=provider.id)
        for _ in range(2)
    ]
    return {"name": name, "class": provider_class, "row": provider, "instances": made}


def link(model_registry: Any, *instances: Any) -> None:
    """Put ``instances`` in EXT_AI's root rotation."""
    root = EXT_AI.root
    assert root is not None
    links = as_root(RotationProviderInstanceManager, model_registry)
    for instance in instances:
        links.create(rotation_id=root.target_id, provider_instance_id=instance.id)


def delete_provider(model_registry: Any, probe: Dict[str, Any]) -> None:
    as_root(ProviderManager, model_registry).delete(probe["row"].id)


class TestRootReadsCountLiveRows(ExtensionServerMixin):
    extension_class = EXT_AI

    def test_a_deleted_root_rotation_is_no_root(self, monkeypatch, model_registry):
        name = unique("probe")
        monkeypatch.setattr(EXT_AI, "name", name)
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", None)
        rotations = as_root(RotationManager, model_registry)
        rotation = rotations.create(name=root_rotation_name(name), description="d")
        rotations.delete(rotation.id)
        assert EXT_AI.root is None

    def test_a_deleted_provider_serves_no_instance(self, probe, model_registry):
        instance = probe["instances"][0]
        assert EXT_AI.provider_class_for(instance) is probe["class"]
        delete_provider(model_registry, probe)
        with pytest.raises(LookupError):
            EXT_AI.provider_class_for(instance)

    async def test_a_rotation_over_named_providers_skips_deleted_instances(
        self, probe, model_registry, monkeypatch
    ):
        root = EXT_AI.root
        assert root is not None
        rotated: List[List[str]] = []

        async def capture(call: Any, *args: Any, **kwargs: Any) -> Any:
            rotated.append([str(i) for i in kwargs["provider_instance_ids"]])
            return "ran"

        monkeypatch.setattr(root, "arotate", capture)
        gone, kept = probe["instances"]
        link(model_registry, gone, kept)
        as_root(ProviderInstanceManager, model_registry).delete(gone.id)
        assert await EXT_AI.rotate_among([probe["name"]], "nothing") == "ran"
        assert rotated == [[str(kept.id)]]

    async def test_a_rotation_over_a_deleted_provider_has_nothing_to_run(
        self, probe, model_registry, monkeypatch
    ):
        root = EXT_AI.root
        assert root is not None

        async def never(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("rotated over a deleted provider's instances")

        monkeypatch.setattr(root, "arotate", never)
        delete_provider(model_registry, probe)
        with pytest.raises(HTTPException) as refused:
            await EXT_AI.rotate_among([probe["name"]], "nothing")
        assert refused.value.status_code in (404, 503)

    def test_a_server_chain_skips_a_deleted_providers_instances(
        self, probe, model_registry
    ):
        root = EXT_AI.root
        assert root is not None
        ids = {str(i.id) for i in probe["instances"]}
        assert ids <= set(EXT_AI._chain_for(root, [probe["name"]], None, None))
        delete_provider(model_registry, probe)
        assert not ids & set(EXT_AI._chain_for(root, [probe["name"]], None, None))

    async def test_rotate_on_instance_finds_no_deleted_providers_instance(
        self, probe, model_registry, monkeypatch
    ):
        root = EXT_AI.root
        assert root is not None

        async def never(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("ran on a deleted provider's instance")

        monkeypatch.setattr(root, "arotate", never)
        delete_provider(model_registry, probe)
        with pytest.raises(HTTPException) as refused:
            await EXT_AI.rotate_on_instance(str(probe["instances"][0].id), "nothing")
        assert refused.value.status_code == 404

    async def test_the_instances_are_looked_up_off_the_event_loop(
        self, probe, model_registry, monkeypatch
    ):
        """Every other request on the worker waits for what the loop does."""
        root = EXT_AI.root
        assert root is not None

        async def ran(*args: Any, **kwargs: Any) -> Any:
            return "ran"

        monkeypatch.setattr(root, "arotate", ran)
        monkeypatch.setattr(
            EXT_AI, "withheld_instances", classmethod(lambda cls, registry: {"none"})
        )
        instance_id = str(probe["instances"][0].id)
        link(model_registry, probe["instances"][0])
        threads: List[int] = []

        def record(*args: Any) -> None:
            threads.append(threading.get_ident())

        for call in (
            lambda: EXT_AI.rotate_provider("nothing"),
            lambda: EXT_AI.rotate_among([probe["name"]], "nothing"),
            lambda: EXT_AI.rotate_among(
                [probe["name"]], "nothing", instance_ids=[instance_id]
            ),
            lambda: EXT_AI.rotate_on_instance(instance_id, "nothing"),
        ):
            threads.clear()
            event.listen(Engine, "before_cursor_execute", record)
            try:
                assert await call() == "ran"
            finally:
                event.remove(Engine, "before_cursor_execute", record)
            assert threads and threading.get_ident() not in threads

    async def test_an_instance_outside_the_rotation_is_not_read(
        self, probe, model_registry, monkeypatch
    ):
        """A provider's other instances are its users' own: a call the
        rotation serves read them all, however many users had one."""
        root = EXT_AI.root
        assert root is not None
        linked, _other = probe["instances"]
        link(model_registry, linked)
        assert EXT_AI._instance_ids_among(root, [probe["name"]]) == [linked.id]

    async def test_a_withheld_instance_is_never_among_them(
        self, probe, model_registry, monkeypatch
    ):
        """The query leaves it out: it is read for no call."""
        root = EXT_AI.root
        assert root is not None
        link(model_registry, *probe["instances"])
        ids = [str(i.id) for i in probe["instances"]]
        used: List[str] = []

        async def ran(*args: Any, provider_instance_ids: Any, **kwargs: Any) -> None:
            used[:] = [str(i) for i in provider_instance_ids]

        monkeypatch.setattr(root, "arotate", ran)
        await EXT_AI.rotate_among([probe["name"]], "nothing")
        assert sorted(used) == sorted(ids)
        withheld = {ids[0]}
        monkeypatch.setattr(
            EXT_AI, "withheld_instances", classmethod(lambda cls, registry: withheld)
        )
        await EXT_AI.rotate_among([probe["name"]], "nothing")
        assert used == [ids[1]]
        withheld.add(ids[1])
        with pytest.raises(HTTPException) as refused:
            await EXT_AI.rotate_among([probe["name"]], "nothing")
        assert refused.value.status_code == 503

    def test_instances_of_lists_no_deleted_providers_instance(
        self, probe, model_registry
    ):
        ids = {str(i.id) for i in probe["instances"]}
        assert ids <= {entry["id"] for entry in EXT_AI.instances_of()}
        delete_provider(model_registry, probe)
        assert not ids & {entry["id"] for entry in EXT_AI.instances_of()}


class TestCreatesLinkOnlyLiveRows(ExtensionServerMixin):
    extension_class = EXT_AI

    def _deleted(self, manager_class: Any, model_registry: Any, **fields: Any) -> Any:
        manager = as_root(manager_class, model_registry)
        row = manager.create(**fields)
        manager.delete(row.id)
        return row

    def _live_extension(self, model_registry: Any) -> Any:
        return as_root(ExtensionManager, model_registry).create(
            name=unique("probe_ext_")
        )

    def _live_provider(self, model_registry: Any) -> Any:
        return as_root(ProviderManager, model_registry).create(name=unique("probe_"))

    def _refused(self, create: Any) -> None:
        with pytest.raises(HTTPException) as refused:
            create()
        assert refused.value.status_code == 404

    def test_no_instance_of_a_deleted_provider(self, admin_a, model_registry):
        provider = self._deleted(ProviderManager, model_registry, name=unique("probe_"))
        instances = ProviderInstanceManager(
            model_registry=model_registry, requester_id=admin_a.id
        )
        self._refused(
            lambda: instances.create(name=unique("probe_"), provider_id=provider.id)
        )

    def test_no_provider_extension_of_a_deleted_provider(self, model_registry):
        provider = self._deleted(ProviderManager, model_registry, name=unique("probe_"))
        extension = self._live_extension(model_registry)
        links = as_root(ProviderExtensionManager, model_registry)
        self._refused(
            lambda: links.create(provider_id=provider.id, extension_id=extension.id)
        )

    def test_no_provider_extension_of_a_deleted_extension(self, model_registry):
        provider = self._live_provider(model_registry)
        extension = self._deleted(
            ExtensionManager, model_registry, name=unique("probe_ext_")
        )
        links = as_root(ProviderExtensionManager, model_registry)
        self._refused(
            lambda: links.create(provider_id=provider.id, extension_id=extension.id)
        )

    def test_no_ability_link_to_a_deleted_provider_extension(self, model_registry):
        extension = self._live_extension(model_registry)
        link = self._deleted(
            ProviderExtensionManager,
            model_registry,
            provider_id=self._live_provider(model_registry).id,
            extension_id=extension.id,
        )
        ability = as_root(AbilityManager, model_registry).create(
            name=unique("probe_ability_"), extension_id=extension.id
        )
        abilities = as_root(ProviderExtensionAbilityManager, model_registry)
        self._refused(
            lambda: abilities.create(
                provider_extension_id=link.id, ability_id=ability.id
            )
        )

    def test_no_ability_link_to_a_deleted_ability(self, model_registry):
        extension = self._live_extension(model_registry)
        link = as_root(ProviderExtensionManager, model_registry).create(
            provider_id=self._live_provider(model_registry).id,
            extension_id=extension.id,
        )
        ability = self._deleted(
            AbilityManager,
            model_registry,
            name=unique("probe_ability_"),
            extension_id=extension.id,
        )
        abilities = as_root(ProviderExtensionAbilityManager, model_registry)
        self._refused(
            lambda: abilities.create(
                provider_extension_id=link.id, ability_id=ability.id
            )
        )

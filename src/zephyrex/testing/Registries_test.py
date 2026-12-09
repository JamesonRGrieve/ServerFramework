# SPDX-License-Identifier: AGPL-3.0-or-later
"""The registry guard: what it calls a leak, and that it guards every
module-level registry in the source (zephyrex.testing.registries)."""

import ast
import importlib
from pathlib import Path
from typing import Any, Set

from zephyrex.testing import registries
from zephyrex.testing.registries import compare, fingerprint, leaks

SRC = Path(registries.__file__).resolve().parents[2]
REGISTRY_WORDS = ("registry", "hooks", "handlers", "listeners", "subscribers", "slots")
CONTAINERS = ("dict", "list", "set", "defaultdict", "OrderedDict")


def _is_container(value: ast.expr) -> bool:
    if isinstance(value, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp)):
        return True
    if isinstance(value, ast.Call):
        func = value.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        return name in CONTAINERS or name.endswith("Registry") or _is_slot(value)
    return False


def _is_slot(value: ast.expr) -> bool:
    """An extension slot, or a group of them, whatever its name."""
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    return name.startswith("ExtensionSlot") or name.endswith("Slots")


def scanned() -> Set[str]:
    """Every module-level container in shipped source whose name says it
    is a registry."""
    found = set()
    for path in sorted((SRC / "zephyrex").rglob("*.py")):
        if path.name.endswith("_test.py") or path.name == "conftest.py":
            continue
        relative = path.relative_to(SRC).with_suffix("")
        if relative.parts[:2] == ("zephyrex", "testing"):
            continue
        module = ".".join(relative.parts)
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and (
                    _is_slot(value)
                    or (
                        any(w in target.id.lower() for w in REGISTRY_WORDS)
                        and _is_container(value)
                    )
                ):
                    found.add(f"{module}.{target.id}")
    return found


def test_every_registry_in_the_source_is_declared_or_excluded() -> None:
    declared = {r.name for r in registries.REGISTRIES}
    assert not declared & set(registries.EXCLUDED), "declared and excluded"
    found = scanned()
    assert {"zephyrex.extensions.webhooks.BLL_Webhooks.WEBHOOK_REGISTRY"} <= found
    undeclared = sorted(found - declared - set(registries.EXCLUDED))
    assert not undeclared, (
        "module-level registries the guard does not know: declare each in "
        "zephyrex.testing.registries.REGISTRIES or EXCLUDED (with why): "
        + ", ".join(undeclared)
    )
    gone = sorted((declared | set(registries.EXCLUDED)) - found)
    assert not gone, f"declared but no longer in the source: {gone}"


def test_every_declared_registry_resolves() -> None:
    for registry in registries.REGISTRIES:
        module = importlib.import_module(registry.module)
        assert hasattr(module, registry.attribute), registry.name


def _change(before, after):
    return compare(fingerprint(before), fingerprint(after))


def test_a_cleared_registry_is_a_leak() -> None:
    handler = object()
    change = _change({"a": handler}, {})
    assert change.removed == ["['a']"] and not change.added


def test_a_swapped_handler_is_a_leak() -> None:
    change = _change({"a": object()}, {"a": object()})
    assert change.replaced == ["['a']"]


def test_a_registry_put_back_is_no_leak() -> None:
    handler = object()
    registry = {"a": handler}
    before = fingerprint(registry)
    registry.clear()
    registry["a"] = handler
    assert compare(before, fingerprint(registry)) == compare(before, before)


def test_an_addition_is_counted_not_failed() -> None:
    handler = object()
    change = _change({"a": handler}, {"a": handler, "b": object()})
    assert change.added == ["['b']"] and not change.removed and not change.replaced
    listeners = [handler]
    grown = _change(listeners, listeners + [object()])
    assert grown.added and not grown.removed


def test_a_list_losing_an_item_is_a_leak() -> None:
    first, second = object(), object()
    assert _change([first, second], [first]).removed


def test_filling_an_empty_hook_slot_is_an_addition() -> None:
    change = _change({"before": None}, {"before": object()})
    assert change.added and not change.replaced
    emptied = _change({"before": object()}, {"before": None})
    assert emptied.removed


def test_leaks_name_the_registry_and_count_additions() -> None:
    handler = object()
    before = {"x.REG": fingerprint({"a": handler})}
    after = {"x.REG": fingerprint({"b": handler})}
    leaked, added = leaks(before, after)
    assert leaked == ["x.REG: removed ['a']"] and added == 1


def test_a_registry_first_imported_by_the_test_is_an_addition() -> None:
    leaked, added = leaks({}, {"x.REG": fingerprint({"a": object()})})
    assert not leaked and added == 1


def _handler() -> None:
    """A registered handler, defined once here."""


def _fresh_definition_of_handler():
    """The same definition run again, as a module loaded afresh does."""
    namespace: dict = {"__name__": _handler.__module__}
    exec("def _handler() -> None:\n    pass\n", namespace)
    fresh = namespace["_handler"]
    assert fresh is not _handler and fresh.__qualname__ == _handler.__qualname__
    return fresh


def test_the_same_definition_registered_again_is_no_leak() -> None:
    change = _change({"a": _handler}, {"a": _fresh_definition_of_handler()})
    assert change == _change({"a": _handler}, {"a": _handler})


def test_a_stub_in_place_of_a_handler_is_still_a_leak() -> None:
    assert _change({"a": _handler}, {"a": lambda: None}).replaced == ["['a']"]

    def stub() -> None:
        pass

    assert _change({"a": _handler}, {"a": stub}).replaced == ["['a']"]


def test_a_bound_method_counts_by_its_function() -> None:
    class Owner:
        def handle(self) -> None:
            pass

    first, second = Owner(), Owner()
    assert _change([first.handle], [second.handle]) == _change([], [])
    assert _change({"a": first.handle}, {"a": second.handle}) == _change({}, {})


def test_a_list_of_dicts_compares_without_hashing_them() -> None:
    handler = object()
    hooks = [{"before": handler}]
    assert not _change(hooks, hooks + [{"after": handler}]).removed
    lost = _change([{"before": handler}, {"after": handler}], [{"after": handler}])
    assert lost.removed


def test_an_equal_record_registered_again_is_no_leak() -> None:
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Target:
        language: str
        generator: object

    again = _change(
        {"py": Target("python", _handler)}, {"py": Target("python", _handler)}
    )
    assert again == _change({}, {})
    other = _change(
        {"py": Target("python", _handler)}, {"py": Target("rust", _handler)}
    )
    assert other.replaced == ["['py']"]


class HookRegistry:
    """Stands in for the managers' hook table: the guard knows it by name."""

    def __init__(self) -> None:
        self.hooks: dict = {}


def test_a_hook_added_to_a_managers_table_is_an_addition() -> None:
    table = HookRegistry()
    table.hooks["delete"] = {"before": [{"func": _handler}], "after": []}
    before = fingerprint(table)
    table.hooks["delete"]["after"].append({"func": lambda: None})
    change = compare(before, fingerprint(table))
    assert change.added and not change.removed and not change.replaced


def test_a_hook_lost_from_a_managers_table_is_a_leak() -> None:
    table = HookRegistry()
    table.hooks["delete"] = {"before": [{"func": _handler}], "after": []}
    before = fingerprint(table)
    table.hooks["delete"]["before"].clear()
    assert compare(before, fingerprint(table)).removed


def test_a_managers_table_swapped_for_another_is_a_leak() -> None:
    first, second = HookRegistry(), HookRegistry()
    assert compare(fingerprint(first), fingerprint(second)).replaced


def test_an_extension_slot_counts_by_its_provider() -> None:
    from zephyrex.lib.ExtensionSlot import ExtensionSlot, ExtensionSlots

    slot: ExtensionSlot[..., None] = ExtensionSlot("probe")
    empty = fingerprint(slot)
    slot.register(_handler)
    assert compare(empty, fingerprint(slot)).added
    filled = fingerprint(slot)
    slot.register(_fresh_definition_of_handler())
    assert compare(filled, fingerprint(slot)) == compare(filled, filled)
    slot.register(lambda *a: None)
    assert compare(filled, fingerprint(slot)).replaced
    slot.clear()
    assert compare(filled, fingerprint(slot)).removed

    slots: ExtensionSlots[..., None] = ExtensionSlots("probes")
    slots.register("a", _handler)
    before = fingerprint(slots)
    slots.unregister("a")
    assert compare(before, fingerprint(slots)).removed


def test_a_tests_own_manager_is_not_watched() -> None:
    from zephyrex.testing.registries import _shipped

    assert _shipped(type("M", (), {"__module__": "zephyrex.logic.BLL_Auth.user"}))
    for module in ("src.zephyrex.lib.CustomRoute_http_test", "zephyrex.x_test"):
        assert not _shipped(type("M", (), {"__module__": module}))

    class Local:
        pass

    Local.__module__ = "zephyrex.logic.BLL_Auth.user"
    assert not _shipped(Local)


def _made(name: str) -> Any:
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    made: Any = type(
        name,
        (AbstractBLLManager,),
        {"__module__": "zephyrex.extensions.federation.BLL_Federation_Typed"},
    )
    # Its own table, as hook_bll gives it one (a HookRegistry, read by the
    # guard through its ``hooks``).
    made._hook_registry.hooks = {"create": {"before": [{"handler": len}]}}
    return made


def test_a_class_made_at_run_time_and_collected_reports_nothing() -> None:
    """Federation makes a manager per remote type with ``type()``, under its
    own module's name. One collected between the snapshots has no table
    left to leak: the test that held the worker is not blamed (sflogic-79)."""
    import gc

    from zephyrex.testing import registries

    made = _made("probe_collectedManager")
    before = registries.snapshot()
    assert any("probe_collectedManager#" in name for name in before)
    del made
    gc.collect()
    assert registries.leaks(before, registries.snapshot())[0] == []


def test_a_class_made_at_run_time_and_kept_is_still_watched() -> None:
    from zephyrex.testing import registries

    kept = {"manager": _made("probe_keptManager")}
    before = registries.snapshot()
    kept["manager"]._hook_registry.hooks["create"]["before"].clear()
    leaked, _ = registries.leaks(before, registries.snapshot())
    assert any("probe_keptManager#" in entry for entry in leaked), leaked


def test_a_class_made_again_under_one_name_is_not_its_predecessor() -> None:
    import gc

    from zephyrex.testing import registries

    first = _made("probe_againManager")
    before = registries.snapshot()
    del first
    gc.collect()
    second = _made("probe_againManager")
    second._hook_registry.hooks["create"]["before"].clear()
    assert registries.leaks(before, registries.snapshot())[0] == []


def test_a_class_its_module_holds_keeps_its_plain_name() -> None:
    from zephyrex.logic.BLL_Auth import UserManager
    from zephyrex.testing.registries import _class_key, _held_by_its_module

    assert _held_by_its_module(UserManager)
    assert "#" not in _class_key(UserManager)

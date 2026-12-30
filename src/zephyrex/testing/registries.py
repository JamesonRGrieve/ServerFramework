# SPDX-License-Identifier: AGPL-3.0-or-later
"""The module-level registries a test must leave as it found them.

A test that clears or swaps a registry entry and does not put it back
breaks whatever test runs next on its worker, in a file that has nothing to
do with it: EP_Webhooks_test's fixture cleared WEBHOOK_REGISTRY, and main's
email DeliveryWebhooks_test went red once a70f80e7 moved files between xdist
workers (SF Providers, 2026-12-08). The guard in ``zephyrex.testing.fixtures``
fingerprints every registry declared here before and after each test and
fails the test that removed or replaced an entry.

Adding an entry is only counted (phase 1): importing an extension for the
first time inside a test registers its handlers, which is no leak. Filling
an empty slot (``None`` to a hook) counts as adding.

The registries are declared here, not found by their names, and
``Registries_test`` scans the source for module-level registries so a new
one cannot go unguarded: each is declared or excluded with its reason.
"""

import dataclasses
import itertools
import sys
import types
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass(frozen=True)
class Registry:
    module: str
    attribute: str
    owner: str

    @property
    def name(self) -> str:
        return f"{self.module}.{self.attribute}"


REGISTRIES: Tuple[Registry, ...] = (
    Registry(
        "zephyrex.extensions.webhooks.BLL_Webhooks", "WEBHOOK_REGISTRY", "webhooks"
    ),
    Registry(
        "zephyrex.extensions.email.EXT_EMail", "_EMAIL_DELIVERY_SUBSCRIBERS", "email"
    ),
    Registry("zephyrex.extensions.email.InboundEmail", "_LISTENERS", "email"),
    Registry("zephyrex.database.HookRegistries", "_acl_hooks", "core"),
    Registry("zephyrex.database.HookRegistries", "_invitation_hooks", "core"),
    Registry("zephyrex.logic.BLL_Auth._shared", "lockout_slots", "auth"),
    Registry(
        "zephyrex.logic.BLL_Auth._shared", "resolve_api_key_principal_slot", "auth"
    ),
    Registry("zephyrex.logic.BLL_Auth._shared", "_auth_observers", "auth"),
    Registry("zephyrex.logic.BLL_Auth._shared", "_registration_extras", "auth"),
    Registry("zephyrex.logic.LimitedKeys", "_kind_registry", "auth"),
    Registry("zephyrex.logic.LimitedKeys", "resolve_limited_key_slot", "auth"),
    Registry("zephyrex.logic.LegalHolds", "held_users_slot", "privacy"),
    Registry(
        "zephyrex.extensions.cloud.Reserved", "archive_stores_slot", "audit_retention"
    ),
    Registry("zephyrex.logic.RequestPriority", "_fact_registry", "core"),
    Registry("zephyrex.logic.BLL_Auth._shared", "_reauthentication_sources", "auth"),
    Registry("zephyrex.logic.BLL_Auth._shared", "_session_hooks", "auth"),
    Registry("zephyrex.logic.BLL_Auth._shared", "_metadata_hooks", "auth"),
    Registry("zephyrex.lib.Hooks", "_pii_hooks", "core"),
    Registry("zephyrex.lib.Hooks", "_registry_hooks", "core"),
    Registry(
        "zephyrex.extensions.auth_merge.BLL_Auth_Merge", "_HANDLERS", "auth_merge"
    ),
    Registry("zephyrex.logic.AbstractService", "STREAMING_HANDLER_REGISTRY", "core"),
    Registry(
        "zephyrex.extensions.backup_restore.BLL_Backup",
        "BACKUP_REGISTRY",
        "backup_restore",
    ),
    Registry("zephyrex.extensions.CollisionDetection", "_REGISTRY", "core"),
    Registry(
        "zephyrex.extensions.auth_magic_link.BLL_Auth_MagicLink",
        "_send_listeners",
        "auth_magic_link",
    ),
    Registry(
        "zephyrex.extensions.auth_email_verification.BLL_Auth_EmailVerification",
        "_send_listeners",
        "auth_email_verification",
    ),
    Registry("zephyrex.logic.BLL_Auth.account_deletion", "_handlers", "auth"),
)

# Module-level registries the guard leaves alone, and why.
EXCLUDED: Dict[str, str] = {
    "zephyrex.pydantic2.strawberry.contributions._GLOBAL_CONTRIBUTION_REGISTRY": (
        "every app build resets it (prepare_test_registry)"
    ),
    "zephyrex.lib.InboundSecurity._RATE_LIMIT_REGISTRY": (
        "every app build re-registers its routes' limits"
    ),
    "zephyrex.endpoints.Operations.ALERT_REGISTRY": (
        "runtime alerts, appended by the running app"
    ),
    "zephyrex.extensions.federation.BLL_Federation_GQL._global_registry": (
        "every app build merges its schemas afresh"
    ),
    "zephyrex.logic.AbstractLogicManager.hooks._NO_HOOKS": (
        "a constant empty hook table, never registered into"
    ),
    "zephyrex.pydantic2.sqlalchemy.extensions._EXTENSION_REGISTRY_COMPAT": (
        "reset_extension_system() rebinds it on every test app build"
    ),
    "zephyrex.lib.PoolSlots._LOCAL": (
        "slots held for a call: each is given back when its block ends and"
        " lapses with its lease, so none outlives the test that took it"
    ),
}

# A registry's fingerprint: what is in it, by identity.
Fingerprint = Any


def fingerprint(value: Any) -> Fingerprint:
    """A dict as its keys and each value's fingerprint; a list or tuple as
    its items'; a hook table (``HookRegistry``) as its ``hooks`` dict; a
    function or method as where it is defined; anything else by identity
    (``None`` stays ``None``: an empty slot).

    A function counts by its module and qualified name, not its identity:
    every app build runs its extensions' registration again, and an
    extension module loaded afresh registers a new function object of the
    same definition (auth_recovery_questions' merge handler, the meta_sdk
    generators, email's webhook handlers). A test that swaps in a stub, a
    lambda or a mock still changes the definition named."""
    if value is None:
        return None
    if isinstance(value, types.MethodType):
        value = value.__func__
    if isinstance(value, types.FunctionType):
        return ("function", value.__module__, value.__qualname__)
    if isinstance(value, dict):
        return {key: fingerprint(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return tuple(fingerprint(item) for item in value)
    kind_name = type(value).__name__
    if kind_name == "ExtensionSlot":
        # One provider or none: an empty slot is None, as a hook's is.
        return fingerprint(value.provider)
    if kind_name == "ExtensionSlots":
        return fingerprint(dict(value._providers))
    if kind_name.endswith("Slots") and callable(getattr(value, "all", None)):
        # A group of slots (BLL_Auth's LockoutSlots), each by name.
        return fingerprint(value.all())
    hooks = getattr(value, "hooks", None)
    if isinstance(hooks, dict) and kind_name == "HookRegistry":
        return ("HookRegistry", id(value), fingerprint(hooks))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        # A record such as Hooks.SDKTarget, built afresh on each
        # registration: it counts by its type and what it holds.
        kind = type(value)
        fields = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        return ("dataclass", kind.__module__, kind.__qualname__, fingerprint(fields))
    return id(value)


@dataclass
class Change:
    removed: List[str]
    replaced: List[str]
    added: List[str]


def compare(before: Fingerprint, after: Fingerprint, where: str = "") -> Change:
    """What changed between two fingerprints: entries removed or replaced
    (a leak) and entries added (counted)."""
    change = Change([], [], [])
    if before == after:
        return change
    if before is None:
        change.added.append(where or "(filled)")
        return change
    if after is None:
        change.removed.append(where or "(emptied)")
        return change
    if isinstance(before, dict) and isinstance(after, dict):
        for key in before.keys() - after.keys():
            if before[key] is not None:
                change.removed.append(f"{where}[{key!r}]")
        for key in after.keys() - before.keys():
            change.added.append(f"{where}[{key!r}]")
        for key in before.keys() & after.keys():
            inner = compare(before[key], after[key], f"{where}[{key!r}]")
            change.removed += inner.removed
            change.replaced += inner.replaced
            change.added += inner.added
        return change
    if _is_hook_table(before) and _is_hook_table(after) and before[1] == after[1]:
        # The same table: what changed is in its hooks.
        return compare(before[2], after[2], where)
    if (
        isinstance(before, tuple)
        and isinstance(after, tuple)
        and not _is_leaf(before)
        and not _is_leaf(after)
    ):
        if before[: len(after)] == after[: len(before)] and len(after) > len(before):
            change.added.append(f"{where}[+{len(after) - len(before)}]")
            return change
        had, has = _items(before), _items(after)
        if had <= has:
            change.added.append(f"{where}[+{len(has - had)}]")
        else:
            change.removed.append(f"{where}[-{len(had - has)}]")
        return change
    change.replaced.append(where or "(replaced)")
    return change


def _tag(value: Fingerprint) -> Any:
    return value[0] if isinstance(value, tuple) and value else None


def _is_leaf(value: Fingerprint) -> bool:
    """A fingerprint of one entry, not of a collection: a function, a
    dataclass record or a hook table, compared whole."""
    return bool(_tag(value) in ("function", "dataclass", "HookRegistry"))


def _is_hook_table(value: Fingerprint) -> bool:
    return bool(_tag(value) == "HookRegistry")


def _hashable(value: Fingerprint) -> Any:
    """A fingerprint as a set member: a dict (a list of hook tables, say)
    becomes its sorted items."""
    if isinstance(value, dict):
        return (
            "dict",
            tuple(sorted(((repr(k), _hashable(v)) for k, v in value.items()))),
        )
    if isinstance(value, tuple):
        return tuple(_hashable(item) for item in value)
    return value


def _items(value: Tuple[Fingerprint, ...]) -> set:
    return {_hashable(item) for item in value}


def snapshot() -> Dict[str, Fingerprint]:
    """Every declared registry whose module is imported, and every manager
    class's own hook table. Nothing is imported here: a registry whose module
    a test imports first shows up as added."""
    taken: Dict[str, Fingerprint] = {}
    for registry in REGISTRIES:
        module = sys.modules.get(registry.module)
        if module is not None and hasattr(module, registry.attribute):
            taken[registry.name] = fingerprint(getattr(module, registry.attribute))
    for cls in _hooked_classes():
        name = _class_key(cls)
        _watched[name] = cls
        taken[name] = fingerprint(cls.__dict__["_hook_registry"])
    return taken


# A class made at run time (federation's typed managers,
# ``type(f"{resource}Manager", ...)``) lives only while something holds it,
# and ``__subclasses__`` forgets it once it is collected, which can happen
# during any later test (sflogic-79). Each one is keyed by a number of its
# own, so a class made again under the same name is never compared with one
# collected; ``_watched`` holds the keys only while their class lives, so a
# key whose class is gone is skipped rather than reported as emptied.
_tokens: "weakref.WeakKeyDictionary[type, int]" = weakref.WeakKeyDictionary()
_numbers = itertools.count(1)
_watched: "weakref.WeakValueDictionary[str, type]" = weakref.WeakValueDictionary()


def _class_key(cls: type) -> str:
    name = f"{cls.__module__}.{cls.__qualname__}"
    if not _held_by_its_module(cls):
        if cls not in _tokens:
            _tokens[cls] = next(_numbers)
        name += f"#{_tokens[cls]}"
    return f"{name}._hook_registry"


def _collected(name: str, after: Dict[str, Fingerprint]) -> bool:
    """A run-time class's table missing after the test because the class
    itself was collected: there is no registry left to leak."""
    return "#" in name and name not in after and name not in _watched


def _shipped(cls: type) -> bool:
    """A class of the framework's own: not one a test module defines (its
    probe managers, imported as ``src.zephyrex..._test``), nor one defined
    inside a function. A test's own managers are its state, not shared."""
    parts = cls.__module__.split(".")
    return (
        parts[0] == "zephyrex"
        and not parts[-1].endswith("_test")
        and "<locals>" not in cls.__qualname__
    )


def _held_by_its_module(cls: type) -> bool:
    """Whether ``cls``'s module holds it under its own name (else it was made
    at run time and is keyed by a number of its own)."""
    held: Any = sys.modules.get(cls.__module__)
    for part in cls.__qualname__.split("."):
        held = getattr(held, part, None)
        if held is None:
            return False
    return held is cls


def _hooked_classes() -> Iterable[type]:
    """The framework's classes that hold their own hook table (``hook_bll``)."""
    hooks = sys.modules.get("zephyrex.logic.AbstractLogicManager.hooks")
    base = sys.modules.get("zephyrex.logic.AbstractLogicManager.manager")
    root: Optional[type] = getattr(base, "AbstractBLLManager", None) if base else None
    if hooks is None or root is None:
        return ()
    found: List[type] = []
    stack = [root]
    while stack:
        cls = stack.pop()
        if "_hook_registry" in cls.__dict__ and _shipped(cls):
            found.append(cls)
        stack.extend(cls.__subclasses__())
    return found


def leaks(
    before: Dict[str, Fingerprint], after: Dict[str, Fingerprint]
) -> Tuple[List[str], int]:
    """The removed or replaced entries (``registry: entry``) and how many
    were added."""
    leaked: List[str] = []
    added = 0
    for name in before.keys() | after.keys():
        if _collected(name, after):
            continue
        change = compare(before.get(name), after.get(name), "")
        leaked += [f"{name}: removed {entry}" for entry in change.removed]
        leaked += [f"{name}: replaced {entry}" for entry in change.replaced]
        added += len(change.added)
    return sorted(leaked), added

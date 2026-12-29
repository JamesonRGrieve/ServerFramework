# SPDX-License-Identifier: AGPL-3.0-or-later
import functools
import inspect
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
    Type,
    Union,
)

from zephyrex.database.DatabaseManager import RollbackScope
from zephyrex.database.UnitOfWork import current_unit
from zephyrex.lib.ClassMembers import instance_methods
from zephyrex.lib.Logging import logger

if TYPE_CHECKING:
    from zephyrex.logic.AbstractLogicManager.manager import AbstractBLLManager


class HookTiming(Enum):
    """Enumeration for hook execution timing."""

    BEFORE = "before"
    AFTER = "after"


# ---------------------------------------------------------------------------
# Item 21 -- Deterministic ordering / cycle detection
# ---------------------------------------------------------------------------


class HookOrderingError(Exception):
    """Raised at startup when explicit before/after constraints form a cycle.

    The error message names every extension involved in the offending cycle
    so the developer can resolve it without inspecting the registry by hand.
    """


# Generic ParamSpec / typing imports (Item 41).
try:
    from typing import ParamSpec  # Python 3.10+
except ImportError:  # pragma: no cover - fallback for older runtimes
    from typing_extensions import ParamSpec  # type: ignore[assignment]

import typing as _typing  # noqa: E402

_P = ParamSpec("_P")
_R = _typing.TypeVar("_R")


class HookContext(_typing.Generic[_P, _R]):
    """
    Type-safe context object passed to hooks (Item 41).

    ``HookContext[P, R]`` is parameterized by the target method's
    ``ParamSpec`` ``P`` and return type ``R`` so static analysis catches
    hooks that read fields not present on the target. Existing untyped
    hooks (``def my_hook(ctx: HookContext)``) continue to work because
    ``Generic`` is permissive at runtime; deprecation of the untyped path
    is a follow-up.

    Migration guide::

        # Old, still works (deprecated typing):
        def my_hook(ctx: HookContext) -> None:
            user_id = ctx.kwargs["user_id"]   # untyped Any

        # New, fully typed:
        def my_hook(ctx: HookContext[..., User]) -> None:
            user_id = ctx.kwarg("user_id")    # typed accessor

    The typed accessors (``kwarg``, ``arg``, ``set_result``) are runtime
    methods; the static type-correlation is enforced by mypy/pyright when
    callers spell out the parameterization.
    """

    def __init__(
        self,
        manager: "AbstractBLLManager",
        method_name: str,
        args: tuple,
        kwargs: dict,
        result: Any | None = None,
        timing: HookTiming = HookTiming.BEFORE,
    ):
        """
        Initialize hook context.

        Args:
            manager: The manager instance executing the method
            method_name: Name of the method being executed
            args: Positional arguments passed to the method
            kwargs: Keyword arguments passed to the method
            result: Result from method execution (for after hooks)
            timing: When this hook is executing (HookTiming.BEFORE or HookTiming.AFTER)
        """
        self.manager = manager
        self.method_name = method_name
        self.timing = timing
        self.args = list(args)  # Mutable for modification
        self.kwargs = kwargs.copy()  # Mutable for modification
        self.result = result
        self.skip_execution = False
        self.modified_result = None
        self.condition_data = {}  # type: ignore[var-annotated]
        # The call an override made to its parent's method with ``super()``:
        # the same operation, whose hooks run for the override's call too.
        self.via_super = False

    def set_result(self, result: _R) -> None:
        """
        Set a custom result that will override the method's original return value.

        Args:
            result: The custom result to return
        """
        self.modified_result = result  # type: ignore[assignment]

    def skip_method(self) -> None:
        """Skip execution of the original method."""
        self.skip_execution = True

    # -- typed accessors (Item 41) -----------------------------------------

    def kwarg(self, name: str, default: Any | None = None) -> Any:
        """Typed-accessor sugar: return ``kwargs[name]`` or ``default``.

        Authors using ``HookContext[..., R]`` get a typed return shape via
        the param-spec; the runtime falls through to dict.get for safety.
        """
        return self.kwargs.get(name, default)

    def arg(self, index: int, default: Any | None = None) -> Any:
        """Typed-accessor sugar: return ``args[index]`` or ``default``."""
        try:
            return self.args[index]
        except IndexError:
            return default


class HookRegistry:
    """
    Registry for managing hooks at the class level with inheritance support.

    This registry maintains hooks for each method and supports inheritance,
    allowing child classes to inherit hooks from parent classes while
    adding their own.
    """

    def __init__(self, parent_registry: Optional["HookRegistry"] | None = None):
        """
        Initialize hook registry.

        Args:
            parent_registry: Parent registry for inheritance support
        """
        self.parent_registry = parent_registry
        self.hooks: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

        # --- get_hooks memoization (hot-path optimization) -----------------
        # The registry is immutable after startup, yet ``get_hooks`` is called
        # on every hooked BLL operation (get/list/create/update/delete/search)
        # and re-ran Kahn's topological sort while re-walking the parent chain
        # every time. Both are pure recompute over immutable data, so we
        # memoize the fully-combined, sorted result per method name.
        #
        # ``_version`` is a monotonic mutation counter bumped on every write to
        # this registry (see ``_invalidate``). A cached entry records the
        # *chain* version (this registry plus every ancestor), so a hook
        # registered on a parent AFTER a child was built still invalidates the
        # child's cache purely by comparison -- no parent-to-child callback.
        self._version: int = 0
        self._get_hooks_cache: Dict[
            str, Tuple[Tuple[int, ...], Dict[str, List[Dict[str, Any]]]]
        ] = {}

    def _invalidate(self) -> None:
        """Invalidate memoized ``get_hooks`` results after a mutation.

        Bumping ``_version`` changes this registry's contribution to every
        descendant's chain-version, so children recompute lazily on their next
        call. Clearing the local cache drops this registry's own stale entries.
        Every code path that mutates ``self.hooks`` (or the parent linkage)
        MUST call this, or a late-registered hook would be silently missed.
        """
        self._version += 1
        self._get_hooks_cache.clear()

    def _chain_version(self) -> Tuple[int, ...]:
        """Combined mutation-version across this registry and its parent chain.

        A memoized ``get_hooks`` result depends on the hooks on *this* registry
        and on every ancestor (inheritance). Encoding each registry's
        ``_version`` into one tuple lets a cached entry detect a mutation
        anywhere in the chain -- including a hook registered on a parent after
        this child was constructed -- by a single equality check, without a
        parent needing to know its children.
        """
        versions: List[int] = []
        registry: Optional["HookRegistry"] = self
        while registry is not None:
            versions.append(registry._version)
            registry = registry.parent_registry
        return tuple(versions)

    def clear(self) -> None:
        """Clear all hooks from this registry."""
        self.hooks.clear()
        self._invalidate()

    def get_hooks(self, method_name: str) -> Dict[str, List[Dict[str, Any]]]:
        """Every hook on ``method_name``, inherited ones included: ``before`` and
        ``after`` lists in Item 21's order (explicit ``before/after``
        constraints, then priority, then extension name, then function name).

        Memoized per method until a registry in the parent chain changes
        (``_invalidate`` / ``_chain_version``); callers treat it as read-only."""
        version = self._chain_version()
        cached = self._get_hooks_cache.get(method_name)
        if cached is not None and cached[0] == version:
            return cached[1]

        hooks: Dict[str, List[Dict[str, Any]]] = {"before": [], "after": []}

        # Get parent hooks first (for inheritance)
        if self.parent_registry:
            parent_hooks = self.parent_registry.get_hooks(method_name)
            hooks["before"].extend(parent_hooks["before"])
            hooks["after"].extend(parent_hooks["after"])

        # Add our own hooks
        if method_name in self.hooks:
            hooks["before"].extend(self.hooks[method_name]["before"])
            hooks["after"].extend(self.hooks[method_name]["after"])

        # Item 21: apply the deterministic four-tier sort BEFORE returning.
        hooks["before"] = _sort_hooks_topologically(hooks["before"])
        hooks["after"] = _sort_hooks_topologically(hooks["after"])

        self._get_hooks_cache[method_name] = (version, hooks)
        return hooks

    def layer_hooks(
        self, layer: str, operation: str
    ) -> Optional[Dict[str, List[Dict[str, Any]]]]:
        """The hooks on one operation of another layer (``layer_hooks.py``),
        those on all of the layer's operations included; None when there are
        none, as for almost every call."""
        own = self.get_hooks(f"{layer}:{operation}")
        every = self.get_hooks(f"{layer}:*")
        if not (own["before"] or own["after"] or every["before"] or every["after"]):
            return None
        return {
            timing: _sort_hooks_topologically(every[timing] + own[timing])
            for timing in ("before", "after")
        }

    def register_hook(
        self,
        target_class: Type["AbstractBLLManager"],
        method_name: str,
        timing: str,
        hook_func: Callable,
        priority: int = 50,
        condition: Optional[Callable] | None = None,
        before: Optional[List[str]] | None = None,
        after: Optional[List[str]] | None = None,
        blocking: Optional[bool] | None = None,
    ) -> None:
        """Register ``hook_func`` to run ``timing`` ('before' or 'after')
        ``method_name``; lower ``priority`` runs first, and ``before``/``after``
        name extensions it must precede or follow (Item 21). ``blocking``
        (Item 22): True lets the hook's exception propagate; False logs it,
        emits a metric and lets the operation continue; None keeps the
        timing default (BEFORE blocks, AFTER does not)."""
        if method_name not in self.hooks:
            self.hooks[method_name] = {"before": [], "after": []}

        hook_info = {
            "func": hook_func,
            "priority": priority,
            "condition": condition,
            "before": list(before or []),
            "after": list(after or []),
            "blocking": blocking,
            "extension": _hook_extension_name(hook_func),
            "owner": _owning_extension(hook_func),
        }

        self.hooks[method_name][timing].append(hook_info)
        # Sort by priority (lower numbers run first); the get_hooks accessor
        # then applies the full four-tier topological sort.
        self.hooks[method_name][timing].sort(key=lambda x: x["priority"])
        # Registration mutates the registry -- drop any memoized get_hooks
        # result so a hook registered after first use is reflected.
        self._invalidate()


# ---------------------------------------------------------------------------
# Item 21 helpers: extension-name derivation + topological sort
# ---------------------------------------------------------------------------


# Item 22: per-process counter exposed for observability/metric collectors.
# Tests assert against this rather than wiring a real metrics backend.
NON_BLOCKING_HOOK_FAILURES: Dict[str, int] = {}


def _hook_blocking(hook_info: Dict[str, Any], default: bool) -> bool:
    """Resolve the blocking flag for a hook, falling back to ``default``."""
    explicit = hook_info.get("blocking")
    if explicit is None:
        return default
    return bool(explicit)


def _emit_non_blocking_failure_metric(
    method_name: str,
    timing: str,
    hook_func: Callable,
    error: BaseException,
) -> None:
    """Item 22 metric emission for a swallowed hook exception.

    The framework does not bind a specific metrics backend here; this helper
    increments an in-process counter and logs a structured warning. A real
    deployment plugs into Prometheus / OTel via a logger handler or by
    monkey-patching this function at startup.
    """
    metric_key = (
        f"hook.non_blocking_failure"
        f"|method={method_name}"
        f"|timing={timing}"
        f"|hook={getattr(hook_func, '__name__', '<unknown>')}"
    )
    NON_BLOCKING_HOOK_FAILURES[metric_key] = (
        NON_BLOCKING_HOOK_FAILURES.get(metric_key, 0) + 1
    )
    logger.warning(
        f"Non-blocking hook failure: method={method_name} timing={timing}"
        f" hook={getattr(hook_func, '__name__', '<unknown>')}"
        f" error={type(error).__name__}: {error}"
    )


def _hook_extension_name(func: Callable) -> str:
    """Best-effort extension name for a hook function.

    The convention used across the framework's extensions is to put the
    hook in a module path containing the extension name (e.g.
    ``extensions.payment.hooks``). We extract the segment that comes after
    ``extensions.`` if present; otherwise we fall back to the module name.
    """
    module = getattr(func, "__module__", "") or ""
    parts = module.split(".")
    if "extensions" in parts:
        idx = parts.index("extensions")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    # Fall back to the leaf module name -- gives a stable per-file token.
    return parts[-1] if parts else ""


def _owning_extension(func: Callable[..., Any]) -> Optional[str]:
    """The extension whose package defines ``func`` (modules are named
    ``[zephyrex.]extensions.<name>.<file>``); None for the framework's own
    code, helpers beside the extensions included."""
    module = getattr(func, "__module__", "") or ""
    parts = module.removeprefix("zephyrex.").split(".")
    return parts[1] if parts[0] == "extensions" and len(parts) > 2 else None


def _in_this_app(hook_info: Dict[str, Any], context: Any) -> bool:
    """Whether the app making the call loaded the hook's extension. The hook
    tables are the process's: another app's extension registers there too. A
    call whose app is not known runs every hook."""
    owner = hook_info.get("owner")
    if owner is None:
        return True
    registry = getattr(context, "model_registry", None) or getattr(
        getattr(context, "manager", None), "model_registry", None
    )
    extensions = getattr(registry, "extension_registry", None)
    return extensions is None or owner in extensions.extension_names


def _sort_hooks_topologically(hooks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply the Item 21 four-tier deterministic ordering rule.

    Tiers:
      1. Explicit ``before=[ExtName]``/``after=[ExtName]`` constraints
         (topological sort; cycles raise :class:`HookOrderingError`).
      2. ``priority`` (lower runs first).
      3. Extension name (alphabetical).
      4. Hook function name (alphabetical).
    """
    if len(hooks) <= 1:
        return list(hooks)

    # Build an extension -> [hooks] index. Constraints are extension-level.
    by_ext: Dict[str, List[Dict[str, Any]]] = {}
    for h in hooks:
        by_ext.setdefault(h.get("extension", ""), []).append(h)

    # Build dependency graph: edge u -> v means "u must come before v".
    # ``before=[v]`` on u  -> u -> v
    # ``after=[v]`` on u   -> v -> u
    graph: Dict[str, set] = {ext: set() for ext in by_ext.keys()}
    for h in hooks:
        ext = h.get("extension", "")
        for nxt in h.get("before") or []:
            if nxt in graph:
                graph.setdefault(ext, set()).add(nxt)
        for prev in h.get("after") or []:
            if prev in graph:
                graph.setdefault(prev, set()).add(ext)

    # Kahn's algorithm with deterministic tie-break (alphabetical extension).
    in_degree = {ext: 0 for ext in graph}
    for ext, outs in graph.items():
        for out in outs:
            in_degree[out] = in_degree.get(out, 0) + 1

    ordered_exts: List[str] = []
    ready = sorted([ext for ext, d in in_degree.items() if d == 0])
    while ready:
        ext = ready.pop(0)
        ordered_exts.append(ext)
        for out in sorted(graph.get(ext, set())):
            in_degree[out] -= 1
            if in_degree[out] == 0:
                ready.append(out)
        ready.sort()

    if len(ordered_exts) != len(graph):
        # Cycle: name every extension still with non-zero in-degree.
        offenders = sorted(ext for ext, d in in_degree.items() if d > 0)
        raise HookOrderingError(
            "Hook before/after constraints form a cycle among extensions: "
            f"{offenders}"
        )

    # Within each extension bucket, sort by (priority, function_name).
    result: List[Dict[str, Any]] = []
    for ext in ordered_exts:
        bucket = sorted(
            by_ext.get(ext, []),
            key=lambda h: (h.get("priority", 50), getattr(h["func"], "__name__", "")),
        )
        result.extend(bucket)
    return result


def hook_bll(
    target: Union[Type["AbstractBLLManager"], Callable],
    timing: Union[HookTiming, str] = HookTiming.BEFORE,
    priority: int = 50,
    condition: Optional[Callable[[HookContext], bool]] | None = None,
    before: Optional[List[str]] | None = None,
    after: Optional[List[str]] | None = None,
    blocking: Optional[bool] | None = None,
) -> Callable:
    """
    Enhanced hook decorator for BLL methods.

    This decorator allows registration of hooks that execute before or after
    specific methods on BLL manager classes, or all methods of a class.
    Hooks receive a HookContext object that provides access to the manager
    instance, method arguments, and the ability to modify execution.

    Args:
        target: Either a manager class (for all methods) or a specific method reference
        timing: When to execute (HookTiming.BEFORE/AFTER or "before"/"after")
        priority: Execution order (lower numbers run first)
        condition: Optional callable that returns bool for conditional execution
        before: Item 21 -- list of extension names this hook must run BEFORE.
            Resolved as a topological sort; cycles raise HookOrderingError.
        after: Item 21 -- list of extension names this hook must run AFTER.
            Same semantics as ``before``.
        blocking: Item 22 -- if True (default for BEFORE), exceptions from the
            hook propagate. If False (default for AFTER), exceptions are
            logged + a metric is emitted and the operation continues. Pass
            None to accept the timing-default.

    Returns:
        Decorator function that registers the hook

    Examples:
        # Apply to ALL methods of a class
        @hook_bll(ExtensionManager, timing=HookTiming.BEFORE, priority=5)
        def audit_all_operations(context: HookContext) -> None:
            logger.info(f"Executing {context.method_name}")

        # Apply to specific method using method reference
        @hook_bll(ExtensionManager.create, timing=HookTiming.BEFORE, priority=10)
        def validate_creation(context: HookContext) -> None:
            # Validation logic

        # Item 21 -- explicit ordering: audit must run AFTER mfa.
        @hook_bll(UserManager.create, timing=HookTiming.BEFORE, after=["mfa"])
        def audit_logging(context: HookContext) -> None:
            ...
    """
    # Imported here: manager.py imports this module at load time.
    from zephyrex.logic.AbstractLogicManager.manager import AbstractBLLManager

    # Determine if target is a class or method
    if inspect.isclass(target) and issubclass(target, AbstractBLLManager):
        # Class-level hook registration - applies to ALL methods
        target_class = target
        method_names = discover_hookable_methods(target_class)

    elif callable(target):
        # Check if this is a wrapped method from our hook system
        if hasattr(target, "_original_method"):
            # This is a wrapped method - extract the class and method name from the wrapped method
            original_method = target._original_method
            method_name = target.__name__  # This should be the original method name

            # Find the owning class by checking which class has this specific wrapped method
            target_class = None
            # Look for the class that has this specific wrapped method as an attribute
            frame = inspect.currentframe()
            try:
                # Try to get the calling module's globals first
                caller_frame = (
                    frame.f_back.f_back  # type: ignore[union-attr]
                )  # Go up two frames to get the test method frame
                if caller_frame:
                    caller_globals = caller_frame.f_globals
                    for name, obj in caller_globals.items():
                        if (
                            inspect.isclass(obj)
                            and issubclass(obj, AbstractBLLManager)
                            and hasattr(obj, method_name)
                            and getattr(obj, method_name) is target
                        ):
                            target_class = obj
                            break

                # If not found in caller globals, search through key modules only
                if target_class is None:
                    import sys

                    # Only search modules that are likely to contain our classes
                    search_modules = [
                        mod
                        for mod_name, mod in sys.modules.items()
                        if mod is not None
                        and (
                            "test" in mod_name.lower()
                            or "bll" in mod_name.lower()
                            or "logic" in mod_name.lower()
                            or mod_name == "__main__"
                        )
                    ]

                    for module in search_modules:
                        try:
                            for attr_name in dir(module):
                                try:
                                    attr = getattr(module, attr_name, None)
                                    # Only classes are candidates: an attribute
                                    # is never asked for its truth value (an
                                    # array's raises).
                                    if (
                                        inspect.isclass(attr)
                                        and issubclass(attr, AbstractBLLManager)
                                        and hasattr(attr, method_name)
                                        and getattr(attr, method_name) is target
                                    ):
                                        target_class = attr
                                        break
                                except (TypeError, AttributeError, ImportError):
                                    continue
                        except (TypeError, AttributeError, ImportError):
                            continue
                        if target_class:
                            break

            finally:
                del frame  # Prevent reference cycles

            if target_class is None:
                raise ValueError(
                    f"Could not determine target class for hook target {target!r}. "
                    f"Pass a Manager class or ManagerClass.method_name."
                )

            method_names = [method_name]

        elif hasattr(target, "__self__") and inspect.isclass(target.__self__):
            # This is a bound method to a class (e.g., ManagerForTest.create)
            target_class = target.__self__  # type: ignore[assignment]
            method_name = target.__name__

            if not issubclass(target_class, AbstractBLLManager):  # type: ignore[arg-type]
                raise ValueError(f"Class {target_class.__name__} is not a BLL manager")  # type: ignore[union-attr]

            method_names = [method_name]

        elif not hasattr(target, "__self__") and hasattr(target, "__qualname__"):
            # Unbound method - extract class from qualname
            parts = target.__qualname__.split(".")
            if len(parts) >= 2:
                class_name = parts[-2]
                method_name = parts[-1]

                # Find the class in the current module context
                import sys

                current_module = sys.modules[target.__module__]

                if hasattr(current_module, class_name):
                    target_class = getattr(current_module, class_name)
                    if not (
                        inspect.isclass(target_class)
                        and issubclass(target_class, AbstractBLLManager)
                    ):
                        raise ValueError(f"Class {class_name} is not a BLL manager")
                else:
                    raise ValueError(
                        f"Could not find class {class_name} in module {target.__module__}"
                    )

                method_names = [method_name]
            else:
                raise ValueError(
                    f"Could not extract class and method from {target!r} "
                    f"(qualname={getattr(target, '__qualname__', '?')}). "
                    f"Pass ManagerClass.method_name."
                )
        else:
            raise ValueError(
                f"Invalid hook target: {target!r} (type={type(target).__name__}). "
                f"Expected a Manager class, Manager.method, or a decorated function."
            )
    else:
        raise ValueError(
            "Target must be either a BLL manager class or a method reference"
        )

    # Convert string timing to enum if needed
    if isinstance(timing, str):
        timing_enum = HookTiming.BEFORE if timing == "before" else HookTiming.AFTER
    else:
        timing_enum = timing

    def decorator(
        hook_func: Callable[[HookContext], Any],
    ) -> Callable[[HookContext], Any]:
        # Register hook for each method
        for method_name in method_names:
            # Verify method exists on class
            if not hasattr(target_class, method_name):
                raise ValueError(
                    f"Method {method_name} not found on class {target_class.__name__}"  # type: ignore[union-attr]
                )

            # Store hook metadata (for the first method if multiple)
            if not hasattr(hook_func, "_hook_metadata"):
                hook_func._hook_metadata = {  # type: ignore[attr-defined]
                    "target_class": target_class,
                    "method_names": method_names,
                    "timing": timing_enum.value,
                    "priority": priority,
                    "condition": condition,
                    "before": list(before or []),
                    "after": list(after or []),
                    "blocking": blocking,
                }

            # Register the hook
            _register_hook_on_class(
                target_class,  # type: ignore[arg-type]
                method_name,
                timing_enum.value,
                hook_func,
                priority,
                condition,
                before=before,
                after=after,
                blocking=blocking,
            )

        return hook_func

    return decorator


def _register_hook_on_class(
    target_class: Type["AbstractBLLManager"],
    method_name: str,
    timing: str,
    hook_func: Callable,
    priority: int,
    condition: Optional[Callable],
    before: Optional[List[str]] | None = None,
    after: Optional[List[str]] | None = None,
    blocking: Optional[bool] | None = None,
) -> None:
    """Register a hook on ``target_class``'s registry (see :meth:`HookRegistry.register_hook`)."""
    if not hasattr(target_class, "_hook_registry"):
        parent_registry = None
        for base in target_class.__bases__:
            if hasattr(base, "_hook_registry"):
                parent_registry = base._hook_registry
                break
        target_class._hook_registry = HookRegistry(parent_registry)

    target_class._hook_registry.register_hook(
        target_class,
        method_name,
        timing,
        hook_func,
        priority,
        condition,
        before=before,
        after=after,
        blocking=blocking,
    )


def discover_hookable_methods(manager_class: Type["AbstractBLLManager"]) -> List[str]:
    """
    Discover all public instance methods that can be hooked.

    Args:
        manager_class: The manager class to inspect

    Returns:
        List of method names that can be hooked
    """
    hookable_methods = []

    for name, method in instance_methods(manager_class):
        # Skip private methods and special methods
        if name.startswith("_"):
            continue

        # Check if it's an instance method
        sig = inspect.signature(method)
        if sig.parameters and "self" in list(sig.parameters.keys())[:1]:
            hookable_methods.append(name)

    return hookable_methods


def auto_register_hooks(manager_class: Type["AbstractBLLManager"]) -> None:
    """
    Automatically create hook points for all public methods.

    Args:
        manager_class: The manager class to set up hooks for
    """
    if not hasattr(manager_class, "_hook_registry"):
        parent_registry = None
        for base in manager_class.__bases__:
            if hasattr(base, "_hook_registry"):
                parent_registry = base._hook_registry
                break
        manager_class._hook_registry = HookRegistry(parent_registry)

    hookable_methods = discover_hookable_methods(manager_class)

    for method_name in hookable_methods:
        if method_name not in manager_class._hook_registry.hooks:
            manager_class._hook_registry.hooks[method_name] = {
                "before": [],
                "after": [],
            }

    # This writes directly into the registry's ``hooks`` map, so drop any
    # memoized get_hooks results to keep the cache honest.
    manager_class._hook_registry._invalidate()


def _should_execute_hook(hook_info: Dict[str, Any], context: HookContext) -> bool:
    """Whether the hook is this app's and its condition lets it run.

    A condition that raises fails closed for a blocking hook: the error
    propagates and the operation does not run, exactly as if the hook body
    had raised. Otherwise a validation hook whose condition hits a missing
    kwarg would be skipped and the operation would proceed unvalidated. A
    non-blocking hook is logged and skipped. Blocking resolves as for the
    hook body (Item 22): BEFORE hooks block by default, AFTER hooks do not."""
    if not _in_this_app(hook_info, context):
        return False
    condition = hook_info.get("condition")
    if condition is None:
        return True

    try:
        return condition(context)  # type: ignore[no-any-return]
    except Exception as e:
        hook_name = getattr(hook_info.get("func"), "__name__", "<unknown>")
        if _hook_blocking(hook_info, default=context.timing is HookTiming.BEFORE):
            logger.error(
                "Condition of blocking %s hook %s on %s raised; failing closed: %s",
                context.timing.value,
                hook_name,
                context.method_name,
                e,
            )
            raise
        logger.error(
            "Condition of non-blocking %s hook %s on %s raised; skipping it: %s",
            context.timing.value,
            hook_name,
            context.method_name,
            e,
        )
        return False


_NO_HOOKS: Dict[str, List[Dict[str, Any]]] = {"before": [], "after": []}


async def _observed(coro: Any, hook_info: Dict[str, Any], method_name: str) -> None:
    """An async AFTER hook, run in the background: its failure is logged and
    counted as a sync hook's is (it ran on another thread, where the
    dispatcher's own ``except`` never saw it). It cannot block the
    operation, which has already returned."""
    try:
        await coro
    except Exception as error:  # noqa: BLE001 - reported, as for a sync hook
        func = hook_info["func"]
        logger.error(
            "Error in async after hook %s: %s",
            getattr(func, "__name__", func),
            error,
        )
        _emit_non_blocking_failure_metric(
            method_name=method_name, timing="after", hook_func=func, error=error
        )


def call_with_hooks(
    self: "AbstractBLLManager",
    method_name: str,
    args: tuple,
    kwargs: dict,
    call: Callable[..., Any],
    via_super: bool = False,
) -> Any:
    """:func:`_call_with_hooks`; for a trusted manager
    (``AbstractBLLManager.trusted``) inside ``live_reads``, so its reads, and
    those of managers it calls, stay live even inside an ``audit_reads()``
    block."""
    if getattr(self, "_live_only", False):
        from zephyrex.database.AbstractDatabaseEntity import live_reads

        with live_reads():
            return _call_with_hooks(self, method_name, args, kwargs, call, via_super)
    return _call_with_hooks(self, method_name, args, kwargs, call, via_super)


def _call_with_hooks(
    self: "AbstractBLLManager",
    method_name: str,
    args: tuple,
    kwargs: dict,
    call: Callable[..., Any],
    via_super: bool = False,
) -> Any:
    """``call(*args, **kwargs)`` with ``method_name``'s BEFORE hooks run
    first (they may change the arguments or skip the call) and its AFTER
    hooks after. What every hooked manager method runs through, and what a
    batch ``create(entities=[...])`` runs once per entity, so each hook sees
    one record's fields."""
    # Auto-populate target_id if present and method uses id
    if hasattr(self, "target_id") and self.target_id and "id" not in kwargs:
        if method_name in ["get", "update", "delete"] and not args:
            kwargs["id"] = self.target_id

    hooks = (
        self._hook_registry.get_hooks(method_name)
        if hasattr(self.__class__, "_hook_registry")
        else _NO_HOOKS
    )
    # Most methods have no hooks: call straight through, without a context
    # (it copies the arguments) or the after-hook bookkeeping.
    if not hooks["before"] and not hooks["after"]:
        return call(*args, **kwargs)

    context = HookContext(self, method_name, args, kwargs, timing=HookTiming.BEFORE)  # type: ignore[var-annotated]
    context.via_super = via_super

    # Execute before hooks

    for hook_info in hooks["before"]:
        if _should_execute_hook(hook_info, context):
            try:
                hook_info["func"](context)
                # Update kwargs with any modifications from the hook
                kwargs.update(context.kwargs)
            except Exception as e:
                # Item 22: BEFORE hooks default blocking=True (security
                # and validation must fail loudly). Authors that
                # explicitly opt out via blocking=False get the
                # log+metric+continue path.
                if _hook_blocking(hook_info, default=True):
                    logger.error(
                        f"Error in before hook {hook_info['func'].__name__}: {e}"
                    )
                    raise
                _emit_non_blocking_failure_metric(
                    method_name=method_name,
                    timing="before",
                    hook_func=hook_info["func"],
                    error=e,
                )

    # Check if we should skip the original method
    if context.skip_execution:
        result = context.modified_result
    else:
        # Call the original method with potentially modified arguments
        result = call(*context.args, **kwargs)

    # Update context with result for after hooks
    context.result = result
    context.timing = HookTiming.AFTER
    return run_after_hooks(
        context,
        hooks["after"],
        getattr(getattr(self, "model_registry", None), "database_manager", None),
        type(self).__name__,
    )


def run_after_hooks(
    context: Any,
    after: List[Dict[str, Any]],
    database_manager: Any,
    owner: str,
) -> Any:
    """Run the AFTER hooks of a finished operation; returns its result, or
    the one a hook set in its place.

    A dry run (an open rollback scope) records them instead, since their
    effects (mail, uploads, webhooks) don't roll back. Inside a committing
    unit of work they wait for its commit, and a rollback drops them."""
    method_name = context.method_name
    result = context.result
    rollback = getattr(database_manager, "rollback", None)
    unit = current_unit(database_manager) if database_manager is not None else None
    if unit is not None and (unit.state != "open" or not unit.commits):
        unit = None

    def run_after_hook(hook_info: Dict[str, Any]) -> None:
        nonlocal result
        if not _should_execute_hook(hook_info, context):
            return
        try:
            import asyncio

            from zephyrex.logic.BackgroundWork import fire_and_forget

            func = hook_info["func"]
            if asyncio.iscoroutinefunction(func):
                fire_and_forget(
                    _observed(func(context), hook_info, method_name),
                    owner=database_manager,
                )
            else:
                func(context)

            # Check if hook modified the result
            if context.modified_result is not None:
                result = context.modified_result
        except Exception as e:
            # Item 22: AFTER hooks default blocking=False; observers
            # should not break the operation they are observing.
            # Authors that opt in via blocking=True get the
            # propagation path.
            if _hook_blocking(hook_info, default=False):
                logger.error(f"Error in after hook {hook_info['func'].__name__}: {e}")
                raise
            logger.error(f"Error in after hook {hook_info['func'].__name__}: {e}")
            _emit_non_blocking_failure_metric(
                method_name=method_name,
                timing="after",
                hook_func=hook_info["func"],
                error=e,
            )

    def after_commit(hook_info: Dict[str, Any]) -> Callable[[], None]:
        def run() -> None:
            try:
                run_after_hook(hook_info)
            except Exception as e:
                # A blocking hook can no longer undo the commit it follows.
                _emit_non_blocking_failure_metric(
                    method_name=method_name,
                    timing="after",
                    hook_func=hook_info["func"],
                    error=e,
                )
                raise

        return run

    for hook_info in after:
        label = (
            f"{owner}.{method_name}: "
            f"{getattr(hook_info['func'], '__qualname__', hook_info['func'])}"
        )
        if isinstance(rollback, RollbackScope):
            rollback.skipped_hooks.append(label)
            continue
        if unit is not None:
            unit.after_commit(after_commit(hook_info), label)
            continue
        run_after_hook(hook_info)

    return result


def wrap_method_with_hooks(
    manager_class: Type["AbstractBLLManager"], method_name: str
) -> Callable:
    """
    Wrap a method to support hook execution.

    Args:
        manager_class: The manager class containing the method
        method_name: Name of the method to wrap

    Returns:
        Wrapped method that executes hooks
    """
    original_method = getattr(manager_class, method_name)

    def wrapped_method(self: "AbstractBLLManager", *args, **kwargs):
        # A batch create runs its hooks once per entity, in the base
        # ``create`` loop (``call_with_hooks``), never once for the list:
        # a hook checking or filling one record's fields would see none.
        if method_name == "create" and isinstance(kwargs.get("entities"), list):
            return original_method(self, *args, **kwargs)
        return call_with_hooks(
            self,
            method_name,
            args,
            kwargs,
            lambda *call_args, **call_kwargs: original_method(
                self, *call_args, **call_kwargs
            ),
            via_super=getattr(type(self), method_name, None) is not wrapped_method,
        )

    # Look like the raw method: name, docs, framework-decorator markers
    # (``@custom_route``, ``@rate_limit``; router/SDK discovery walks
    # ``vars(manager_cls)``) and, through ``__wrapped__``, its signature, which
    # the route layer reads to decide what to pass (``include``, ``fields``).
    functools.update_wrapper(wrapped_method, original_method)
    wrapped_method._original_method = original_method  # type: ignore[attr-defined]

    return wrapped_method

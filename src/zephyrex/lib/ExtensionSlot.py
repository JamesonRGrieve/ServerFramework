# SPDX-License-Identifier: AGPL-3.0-or-later
"""Typed seams through which core calls an extension that may not be loaded.

Core may not import an extension, so an extension hands core its functions
when its module loads, and core calls them through a slot. A slot's type
says what the function takes and answers, so mypy checks both the
registration and every call; a missing provider is one explicit default at
the call, not an ``if hook is not None`` by hand.

- ``ExtensionSlot[P, R]``: one provider (an extension supplies the function,
  or none does). ``call_or(default, ...)`` calls it, or answers ``default``
  when none is registered. What the provider raises propagates: a refusal
  it raises (a lockout's 429, a revoked session's 401) is the answer.
- ``ExtensionSlots[P, R]``: providers by name, several at once (each
  extension contributes its own). ``each(...)`` calls them in registration
  order and yields ``(name, answer)``; one that raises is logged and
  skipped, so the caller keeps its default for that name and the others
  still answer.
"""

from __future__ import annotations

from typing import (
    Callable,
    Dict,
    Generic,
    Iterator,
    Optional,
    ParamSpec,
    Tuple,
    TypeVar,
)

P = ParamSpec("P")
R = TypeVar("R")


class ExtensionSlot(Generic[P, R]):
    """One provider of a function core calls, or none."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._provider: Optional[Callable[P, R]] = None

    def register(self, provider: Callable[P, R]) -> None:
        """Install ``provider``, replacing any earlier one (a module reload,
        or a test's stand-in)."""
        self._provider = provider

    def clear(self) -> None:
        """Remove the provider, as if its extension were not loaded."""
        self._provider = None

    @property
    def provider(self) -> Optional[Callable[P, R]]:
        """The registered provider, or None."""
        return self._provider

    def __bool__(self) -> bool:
        return self._provider is not None

    def call_or(self, default: R, *args: P.args, **kwargs: P.kwargs) -> R:
        """The provider's answer, or ``default`` without one."""
        provider = self._provider
        if provider is None:
            return default
        return provider(*args, **kwargs)

    def __repr__(self) -> str:
        state = "registered" if self._provider is not None else "empty"
        return f"<ExtensionSlot {self.name} {state}>"


class ExtensionSlots(Generic[P, R]):
    """Providers of one function by name, each answering for itself."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._providers: Dict[str, Callable[P, R]] = {}

    def register(self, name: str, provider: Callable[P, R]) -> None:
        """Add ``provider`` under ``name``. One of the same name is replaced
        in place (a module reload), keeping its place in the order."""
        self._providers[name] = provider

    def unregister(self, name: str) -> None:
        self._providers.pop(name, None)

    def names(self) -> Tuple[str, ...]:
        return tuple(self._providers)

    def each(self, *args: P.args, **kwargs: P.kwargs) -> Iterator[Tuple[str, R]]:
        """``(name, answer)`` for every provider, in registration order. One
        that raises is logged and skipped."""
        from zephyrex.lib.Logging import logger

        for name, provider in list(self._providers.items()):
            try:
                answer = provider(*args, **kwargs)
            except Exception as error:
                logger.warning("%s provider %s failed: %s", self.name, name, error)
                continue
            yield name, answer

    def __len__(self) -> int:
        return len(self._providers)

    def __repr__(self) -> str:
        return f"<ExtensionSlots {self.name} {list(self._providers)}>"

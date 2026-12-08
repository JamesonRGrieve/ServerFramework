# SPDX-License-Identifier: AGPL-3.0-or-later
"""A set that iterates in insertion order, kept in a dict's keys.

The extension registry (``ExtensionRegistry.extensions``) and the model
registry (``ModelRegistry.bound_models``) add each member after the ones
it depends on and rely on iterating them back in that order. They used
``ordered_set.OrderedSet`` (last release 2022), of which they need only
what a dict already gives: ``add`` keeps the first insertion's position,
membership is a hash lookup, iteration and ``reversed`` follow insertion
order, and ``copy`` keeps it. Indexing by position, which ``ordered_set``
also offered, is left out: nothing used it.
"""

from typing import Dict, Generic, Iterable, Iterator, MutableSet, Optional, TypeVar

T = TypeVar("T")


class OrderedSet(MutableSet[T], Generic[T]):
    __slots__ = ("_items",)

    def __init__(self, items: Optional[Iterable[T]] = None) -> None:
        self._items: Dict[T, None] = dict.fromkeys(items or ())

    def __contains__(self, item: object) -> bool:
        return item in self._items

    def __iter__(self) -> Iterator[T]:
        return iter(self._items)

    def __reversed__(self) -> Iterator[T]:
        return reversed(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def add(self, item: T) -> None:
        """Append ``item``; one already present keeps its position."""
        self._items[item] = None

    def discard(self, item: T) -> None:
        self._items.pop(item, None)

    def clear(self) -> None:
        self._items.clear()

    def copy(self) -> "OrderedSet[T]":
        return type(self)(self._items)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({list(self._items)!r})"

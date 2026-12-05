# SPDX-License-Identifier: AGPL-3.0-or-later
"""The harness's Faker, made on first use.

Importing faker loads every locale's provider list (``faker.config``): about
1.1 s per process, paid by every xdist worker at start whether or not it
makes fake data. The harness and the tests hold ``lazy_faker()`` instead of
``Faker()``: a stand-in that imports faker and makes one ``Faker("en_US")``
the first time anything is asked of it, shared by every holder.
"""

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from faker import Faker

LOCALE = "en_US"

_shared: Optional["Faker"] = None


def shared_faker() -> "Faker":
    """The one Faker the harness makes, made now if it was not yet."""
    global _shared
    if _shared is None:
        from faker import Faker

        _shared = Faker(LOCALE)
    return _shared


class LazyFaker:
    """Stands in for a ``Faker``: any attribute is the shared Faker's."""

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(shared_faker(), name)

    def __repr__(self) -> str:
        made = "made" if _shared is not None else "not yet made"
        return f"<LazyFaker {LOCALE}, {made}>"


def lazy_faker() -> Any:
    """A stand-in for ``Faker()``: imports nothing until first used."""
    return LazyFaker()

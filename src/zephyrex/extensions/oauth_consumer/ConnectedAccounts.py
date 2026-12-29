# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which of a user's outside accounts the code running now may use.

Everything may use any of them, unless it runs inside :func:`using_accounts`:
then, at each provider named there, only the accounts named (an agent's turn,
for the accounts connected to the agent). An account that is paused or gone is
then no reason to reach for another: nothing at that provider is used.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import FrozenSet, Iterator, Mapping

# Provider's public name -> ids of the identities that may be used there.
Accounts = Mapping[str, FrozenSet[str]]

_accounts: ContextVar[Accounts] = ContextVar("zephyrex_connected_accounts", default={})


@contextmanager
def using_accounts(accounts: Accounts) -> Iterator[None]:
    """Use only ``accounts`` at the providers they name, in the block."""
    token = _accounts.set(accounts)
    try:
        yield
    finally:
        _accounts.reset(token)


def may_use(provider: str, identity_id: str) -> bool:
    """Whether the code running now may use the identity at ``provider``."""
    chosen = _accounts.get().get(provider)
    return chosen is None or str(identity_id) in chosen

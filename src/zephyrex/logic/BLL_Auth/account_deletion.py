# SPDX-License-Identifier: AGPL-3.0-or-later
"""One event for every account deletion, whatever path deleted it.

An account was deleted three ways (a user deleting themselves, SCIM
deprovisioning through the database layer, admin tooling), and only the
first ran anything after: a SCIM-deleted account kept its sessions, its
OAuth tokens and every row the privacy erasers cover (SF Identity,
2026-12-04). Every path that deletes a user now calls
:func:`account_deleted` once the row is soft-deleted, and an extension that
holds a user's data registers with :func:`on_account_deleted`::

    @on_account_deleted
    def erase_my_rows(user_id: str, model_registry: Any) -> None:
        ...  # idempotent: deletion may be reported more than once

Before the handlers, the framework itself ends the account's access: its
cached row is evicted (the entity cache answered for a deleted user for up to
its TTL), it is forgotten by the current request, and its sessions are
revoked (with ``auth_session``).
"""

from __future__ import annotations

from typing import Any, Callable, List

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

AccountDeletedHandler = Callable[[str, Any], None]

_handlers: List[AccountDeletedHandler] = []


def on_account_deleted(fn: AccountDeletedHandler) -> AccountDeletedHandler:
    """Run ``fn(user_id, model_registry)`` after every account deletion.
    Registering the same function again keeps one entry. Usable as a
    decorator. ``fn`` must be idempotent."""
    if fn not in _handlers:
        _handlers.append(fn)
    return fn


def account_deleted(user_id: str, model_registry: Any) -> None:
    """Report that ``user_id``'s account was deleted (call it after the
    row's soft delete): the framework ends the account's access, then every
    registered handler runs, in registration order. A handler that fails is
    logged and the others still run; nothing is raised to the caller."""
    for name, step in (
        ("evict cached user", _evict_cached_user),
        ("revoke sessions", _revoke_sessions),
    ):
        try:
            step(user_id, model_registry)
        except Exception:  # noqa: BLE001 - one step's failure never skips the rest
            logger.exception("Account deletion of %s: %s failed", user_id, name)
    for handler in list(_handlers):
        try:
            handler(user_id, model_registry)
        except Exception:  # noqa: BLE001 - one handler's failure never skips the rest
            logger.exception(
                "Account deletion of %s: handler %s failed",
                user_id,
                getattr(handler, "__qualname__", handler),
            )


def _evict_cached_user(user_id: str, model_registry: Any) -> None:
    from zephyrex.logic.AbstractLogicManager import evict_cached_requester
    from zephyrex.logic.RequestAuth import forget_requester

    # A database-layer delete (SCIM) passes no manager, so neither has run.
    forget_requester(user_id)
    evict_cached_requester(user_id)


def _revoke_sessions(user_id: str, model_registry: Any) -> None:
    from zephyrex.logic.BLL_Auth._shared import _session_hooks

    revoke = _session_hooks["revoke_user_sessions"]
    if revoke is not None:
        revoke(
            user_id=user_id, requester_id=env("ROOT_ID"), model_registry=model_registry
        )

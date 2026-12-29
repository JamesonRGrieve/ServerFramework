# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether a requester can see an account, for a grant or an invitation.

An ACL grant, a share or a direct invitation goes only to an account the
giver can see: themselves, or someone in a live team of their hierarchy
(the users rule in ``database.StaticPermissions``); ROOT and SYSTEM see
everyone. An account outside that is answered as if it did not exist, so a
grant can neither reach a stranger nor tell the giver who has an account::

    from zephyrex.logic.UserVisibility import require_visible_user

    require_visible_user(self.model_registry, self.requester.id, body.user_id)

An extension whose app relates accounts some other way (people linked
through their own records rather than a team) may make those accounts
visible too, with a rule it registers under its own name::

    def partners(model_registry, requester_id, user_id) -> bool:
        ...  # whether user_id is related to requester_id

    register_user_visibility("polycule", partners)

A rule counts only in an app that loaded the extension it is named for (a
registration is process-wide), only for a live account, and only to widen
what the team rule shows: everyone else is still answered 404. A rule that
raises counts as "not related", and the error is logged.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException

from zephyrex.lib.Logging import logger

USER_NOT_FOUND = "User not found"

#: ``rule(model_registry, requester_id, user_id)``: whether ``user_id`` is
#: related to ``requester_id`` in the extension's own terms.
UserVisibilityRule = Callable[[Any, str, str], bool]

_RULES: Dict[str, UserVisibilityRule] = {}


def register_user_visibility(name: str, rule: UserVisibilityRule) -> None:
    """Make the accounts ``rule`` relates to a requester visible to them, in
    an app that loaded extension ``name`` (see the module doc). Registering
    the same name again replaces its rule."""
    _RULES[name] = rule


def registered_user_visibility() -> Dict[str, UserVisibilityRule]:
    """Every registered rule, by extension name (process-wide)."""
    return dict(_RULES)


def active_user(model_registry: Any, user_id: str) -> bool:
    """Whether the account may still sign in: live and active, read now. A
    stream that outlives the request that opened it asks this as it goes on:
    a manager takes its requester by id, disabled or not."""
    from zephyrex.logic.BLL_Auth import UserModel
    from zephyrex.logic.RootAccess import live_row

    row = live_row(
        UserModel,
        model_registry,
        where=lambda db: [db.id == str(user_id), db.active.is_(True)],
    )
    return row is not None


def visible_user(
    model_registry: Any, requester_id: str, user_id: Optional[str]
) -> bool:
    """Whether ``requester_id`` can see the live account ``user_id``."""
    if not isinstance(user_id, str) or not user_id.strip():
        return False
    from zephyrex.logic.BLL_Auth import UserModel

    users = UserModel.DB(model_registry.DB.manager.Base)
    if users.exists(
        requester_id=str(requester_id), model_registry=model_registry, id=user_id
    ):
        return True
    if not _related(model_registry, str(requester_id), user_id):
        return False
    from zephyrex.lib.Environment import env

    # Only a live account: the rule's relation may outlive it.
    return bool(
        users.exists(
            requester_id=str(env("ROOT_ID")), model_registry=model_registry, id=user_id
        )
    )


def _related(model_registry: Any, requester_id: str, user_id: str) -> bool:
    """Whether a rule of an extension this app loaded relates the two."""
    if not _RULES:
        return False
    loaded_names = getattr(model_registry, "loaded_extension_names", None)
    if loaded_names is None:
        return False
    loaded = loaded_names()
    for name, rule in list(_RULES.items()):
        if name not in loaded:
            continue
        try:
            if rule(model_registry, requester_id, user_id):
                return True
        except Exception:  # noqa: BLE001 - a failing rule relates no one
            logger.exception(f"User visibility rule {name} failed")
    return False


def require_visible_user(
    model_registry: Any,
    requester_id: str,
    user_id: Optional[str],
    detail: str = USER_NOT_FOUND,
) -> None:
    """404 (``detail``) unless ``requester_id`` can see ``user_id``."""
    if not visible_user(model_registry, requester_id, user_id):
        raise HTTPException(status_code=404, detail=detail)

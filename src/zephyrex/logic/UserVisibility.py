# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether a requester can see an account, for a grant or an invitation.

An ACL grant, a share or a direct invitation goes only to an account the
giver can see: themselves, or someone in a live team of their hierarchy
(the users rule in ``database.StaticPermissions``); ROOT and SYSTEM see
everyone. An account outside that is answered as if it did not exist, so a
grant can neither reach a stranger nor tell the giver who has an account::

    from zephyrex.logic.UserVisibility import require_visible_user

    require_visible_user(self.model_registry, self.requester.id, body.user_id)
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException

USER_NOT_FOUND = "User not found"


def visible_user(
    model_registry: Any, requester_id: str, user_id: Optional[str]
) -> bool:
    """Whether ``requester_id`` can see the live account ``user_id``."""
    if not isinstance(user_id, str) or not user_id.strip():
        return False
    from zephyrex.logic.BLL_Auth import UserModel

    return bool(
        UserModel.DB(model_registry.DB.manager.Base).exists(
            requester_id=str(requester_id),
            model_registry=model_registry,
            id=user_id,
        )
    )


def require_visible_user(
    model_registry: Any,
    requester_id: str,
    user_id: Optional[str],
    detail: str = USER_NOT_FOUND,
) -> None:
    """404 (``detail``) unless ``requester_id`` can see ``user_id``."""
    if not visible_user(model_registry, requester_id, user_id):
        raise HTTPException(status_code=404, detail=detail)

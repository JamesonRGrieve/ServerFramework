# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether an account's email is proved its owner's (#94).

``users.email_verified_at`` is when the account's *current* email was last
proved: a single sign-on that vouches for the address (an OIDC
``email_verified``, a SAML IdP declared ``emails_verified``, an X.509 anchor,
proxy or forward-auth verifier trusted for email, an LDAP directory declared
``emails_verified``), a completed magic-link sign-in to it, or a redeemed
verify link (the ``auth_email_verification`` extension). A proof counts only
for the address the account has at that moment; changing the email clears
it (``UserManager.update``). Nothing else writes the column.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from zephyrex.lib.Environment import env


def _users(model_registry: Any) -> Any:
    from zephyrex.logic.BLL_Auth.user import UserModel

    return UserModel.DB(model_registry.DB.manager.Base)


def mark_email_verified(
    user_id: str, email: Optional[str], model_registry: Any
) -> bool:
    """Record that ``email`` was just proved ``user_id``'s: only when it is
    the account's current email (as registration stores it). Whether it
    was recorded."""
    from zephyrex.logic.BLL_Auth.user import UserManager

    if not email:
        return False
    UserDB = _users(model_registry)
    row = UserDB.get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=user_id,
        allow_nonexistent=True,
    )
    if row is None or row["deleted_at"] is not None:
        return False
    if row["email"] != UserManager._normalize_identifier(email):
        return False
    UserDB.update(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=user_id,
        new_properties={"email_verified_at": datetime.now(timezone.utc)},
    )
    return True


def clear_email_verified(user_id: str, model_registry: Any) -> None:
    """The account's email is no longer proved (it changed)."""
    _users(model_registry).update(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=user_id,
        new_properties={"email_verified_at": None},
    )


def is_email_verified(user: Any, address: Optional[str]) -> bool:
    """Whether ``user`` (a users row or a UserModel) has proved ``address``:
    its email is verified, and is that address as registration stores it.
    The one comparison everything that trusts a verified email reads."""
    from zephyrex.logic.BLL_Auth.user import UserManager

    if user is None or not address:
        return False

    def field(name: str) -> Any:
        # A row is a mapping; a model has attributes.
        return user.get(name) if hasattr(user, "keys") else getattr(user, name, None)

    return field("email_verified_at") is not None and field(
        "email"
    ) == UserManager._normalize_identifier(address)


def email_is_verified_for(
    user_id: str, address: Optional[str], model_registry: Any
) -> bool:
    """``is_email_verified`` for the live account ``user_id``."""
    row = _users(model_registry).get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=user_id,
        allow_nonexistent=True,
    )
    return is_email_verified(row, address)

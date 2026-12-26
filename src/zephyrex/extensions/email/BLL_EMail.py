# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Email extension business logic: the invitation email ``InvitationManager``
sends when it adds an invitee, worded for a new user or for one who already
has an account.
"""

from typing import Any


def send_invitation_email_hook(manager: Any, entity: Any) -> None:
    """Queue the invitation email for a newly added invitee; called by
    ``InvitationManager.add_invitee``. It goes through the extension's root
    rotation, whichever providers the operator configured there."""
    from zephyrex.extensions.email.EXT_EMail import EXT_EMail

    invitation = getattr(entity, "invitation", None)
    if invitation is None or not invitation.code or not getattr(entity, "email", None):
        return
    EXT_EMail.send_invitation_email(
        entity=entity,
        has_account=_has_account(entity, getattr(manager, "model_registry", None)),
    )


def _has_account(entity: Any, model_registry: Any) -> bool:
    """Whether the invitee already has an account: invited by user, or a
    live account signs in by the invited address (SFO #266)."""
    if getattr(entity, "user_id", None):
        return True
    if model_registry is None:
        return False
    from zephyrex.logic.BLL_Auth.user import UserManager

    return UserManager._identifier_taken(
        UserManager._normalize_identifier(entity.email), model_registry
    )

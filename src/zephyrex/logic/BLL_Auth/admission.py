# SPDX-License-Identifier: AGPL-3.0-or-later
"""One rule for every account a sign-in makes on the spot (#90).

A single sign-on method (OAuth/OIDC, SAML, LDAP, Kerberos, RADIUS, X.509,
proxy and forward auth) and the magic link create a local account the first
time someone they vouch for signs in. Whether they may is one decision,
``REGISTRATION_MODE``'s:

- ``open`` and ``sso``: yes;
- ``invite``: only for someone with an invitation pending for an email the
  method vouches for; the invitations admitted on are applied to the new
  account (``apply_admission``);
- ``closed``: no.

A method may add a stricter rule of its own (a RADIUS server's
``jit_create_users``, the magic link refusing under ``sso``), never a looser
one. Every refusal is one 403 shape naming the method. Self-registration
with a password and SCIM provisioning are not sign-ins and keep their own
rules.
"""

from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from zephyrex.lib import Environment
from zephyrex.logic.BLL_Auth._shared import _invitation_hooks

REGISTRATION_CLOSED = "registration_closed"
INVITATION_REQUIRED = "invitation_required"


def admission_refusal(method: str, code: str) -> HTTPException:
    """The one 403 a sign-in that may not make an account answers."""
    message = (
        "User registration is currently closed"
        if code == REGISTRATION_CLOSED
        else "User registration requires an invitation"
    )
    return HTTPException(
        status_code=403,
        detail={"code": code, "message": message, "method": method},
    )


def admit_new_account(
    method: str, vouched_email: Optional[str], model_registry: Any
) -> List[Dict[str, Any]]:
    """Whether a sign-in through ``method`` may make a new account, as
    ``REGISTRATION_MODE`` allows: the invitations it is admitted on (none
    outside ``invite``), or a 403. ``vouched_email`` is an address the
    method vouches for (an IdP's verified email, an address the trust
    anchor or proxy is trusted for), or None; an unvouched address never
    claims an invitation."""
    # Read through the module: the settings object is replaced at boot.
    mode = Environment.settings.REGISTRATION_MODE
    if mode in ("open", "sso"):
        return []
    if mode == "invite":
        pending_for = _invitation_hooks["pending_invitations_for_user"]
        invitations: List[Dict[str, Any]] = []
        if vouched_email and pending_for is not None:
            invitations = list(pending_for("", vouched_email, model_registry) or [])
        if invitations:
            return invitations
        raise admission_refusal(method, INVITATION_REQUIRED)
    raise admission_refusal(method, REGISTRATION_CLOSED)


def apply_admission(
    invitations: List[Dict[str, Any]],
    user_id: str,
    model_registry: Any,
    vouched_email: Optional[str] = None,
) -> None:
    """Apply the invitations a new account was admitted on: the teams and
    roles they grant. ``vouched_email`` is the address the admission was
    matched by (``admit_new_account``'s): an invitation addressed to it is
    the account's only when the method vouched for it."""
    apply_invitation = _invitation_hooks["apply_to_user"]
    if apply_invitation is None:
        return
    for invitation in invitations:
        apply_invitation(
            invitation, user_id, model_registry, vouched_email=vouched_email
        )

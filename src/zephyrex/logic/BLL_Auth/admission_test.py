# SPDX-License-Identifier: AGPL-3.0-or-later
"""The one rule every sign-in that makes an account follows (#90):
``REGISTRATION_MODE`` decides, an invitation counts only for a vouched email,
and every refusal is one 403 shape naming the method."""

from typing import Any, Dict, List, Optional, cast

import pytest
from fastapi import HTTPException

from zephyrex.lib import Environment
from zephyrex.logic.BLL_Auth import _invitation_hooks
from zephyrex.logic.BLL_Auth.admission import admit_new_account, apply_admission

INVITED = "invited@example.com"
INVITATION: Dict[str, Any] = {"id": "inv-1", "team_id": "team-1"}


@pytest.fixture
def hooks(monkeypatch) -> List[Any]:
    """Invitation hooks with one invitation pending for ``INVITED``;
    applied invitations are recorded."""
    applied: List[Any] = []

    def pending_for(_user_id: str, email: str, _registry: Any) -> List[Any]:
        return [INVITATION] if email == INVITED else []

    monkeypatch.setitem(_invitation_hooks, "pending_invitations_for_user", pending_for)
    monkeypatch.setitem(
        _invitation_hooks,
        "apply_to_user",
        lambda invitation, user_id, _registry, vouched_email=None: applied.append(
            (invitation, user_id, vouched_email)
        ),
    )
    return applied


def _mode(monkeypatch, mode: str) -> None:
    monkeypatch.setattr(Environment.settings, "REGISTRATION_MODE", mode)


def _refusal(email: Optional[str]) -> Dict[str, Any]:
    with pytest.raises(HTTPException) as refused:
        admit_new_account("saml", email, None)
    assert refused.value.status_code == 403
    # HTTPException.detail is typed str; admission raises a mapping.
    detail = cast(Dict[str, Any], refused.value.detail)
    return detail


@pytest.mark.parametrize("mode", ["open", "sso"])
def test_open_and_sso_admit_with_no_invitation(monkeypatch, hooks, mode) -> None:
    _mode(monkeypatch, mode)
    assert admit_new_account("kerberos", None, None) == []
    assert admit_new_account("oauth", INVITED, None) == []


def test_closed_refuses_even_an_invitee(monkeypatch, hooks) -> None:
    _mode(monkeypatch, "closed")
    assert _refusal(INVITED) == {
        "code": "registration_closed",
        "message": "User registration is currently closed",
        "method": "saml",
    }


def test_invite_admits_on_the_invitation_for_a_vouched_email(
    monkeypatch, hooks
) -> None:
    _mode(monkeypatch, "invite")
    assert admit_new_account("saml", INVITED, None) == [INVITATION]


@pytest.mark.parametrize("email", [None, "stranger@example.com"])
def test_invite_refuses_without_an_invitation_for_a_vouched_email(
    monkeypatch, hooks, email
) -> None:
    _mode(monkeypatch, "invite")
    assert _refusal(email) == {
        "code": "invitation_required",
        "message": "User registration requires an invitation",
        "method": "saml",
    }


def test_the_admitting_invitations_are_applied_to_the_new_account(hooks) -> None:
    apply_admission([INVITATION], "user-1", None, vouched_email=INVITED)
    assert hooks == [(INVITATION, "user-1", INVITED)]

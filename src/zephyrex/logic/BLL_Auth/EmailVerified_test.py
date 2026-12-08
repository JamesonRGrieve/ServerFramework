# SPDX-License-Identifier: AGPL-3.0-or-later
"""#94: ``users.email_verified_at`` records when the account's current email
was last proved to be its owner's. A proof is recorded only for the address
the account has now; changing the email clears it; nobody sets it by
editing the account; the user view says ``email_verified``."""

import uuid
from typing import Any, Dict

from zephyrex.logic.BLL_Auth.email_verified import mark_email_verified
from zephyrex.testing.factories import create_user, current_if_match


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _me(server: Any, token: str) -> Dict[str, Any]:
    response = server.get("/v1/user", headers=_bearer(token))
    assert response.status_code == 200, response.text
    user: Dict[str, Any] = response.json()["user"]
    return user


def _user(server: Any) -> Any:
    return create_user(server, email=f"ev_{uuid.uuid4().hex[:8]}@example.com")


def _edit(server: Any, token: str, **fields: Any) -> Any:
    headers = {
        **_bearer(token),
        **current_if_match(server, "/v1/user", _bearer(token)),
    }
    return server.put("/v1/user", json={"user": fields}, headers=headers)


def test_a_new_account_is_unverified(server) -> None:
    user = _user(server)
    me = _me(server, user.jwt)
    assert me["email_verified"] is False
    assert me["email_verified_at"] is None


def test_a_proof_of_the_current_address_verifies_it(server) -> None:
    user = _user(server)
    registry = server.app.state.model_registry

    assert mark_email_verified(user.id, user.email.upper(), registry) is True

    me = _me(server, user.jwt)
    assert me["email_verified"] is True
    assert me["email_verified_at"] is not None


def test_a_proof_of_another_address_verifies_nothing(server) -> None:
    user = _user(server)
    registry = server.app.state.model_registry

    assert mark_email_verified(user.id, "someone-else@example.com", registry) is False

    assert _me(server, user.jwt)["email_verified"] is False


def test_changing_the_email_clears_it(server) -> None:
    user = _user(server)
    mark_email_verified(user.id, user.email, server.app.state.model_registry)

    changed = _edit(server, user.jwt, email=f"moved_{uuid.uuid4().hex[:8]}@example.com")

    assert changed.status_code == 200, changed.text
    assert _me(server, user.jwt)["email_verified"] is False


def test_saving_the_same_email_keeps_it(server) -> None:
    user = _user(server)
    mark_email_verified(user.id, user.email, server.app.state.model_registry)

    saved = _edit(server, user.jwt, email=user.email.upper(), first_name="Ada")

    assert saved.status_code == 200, saved.text
    assert _me(server, user.jwt)["email_verified"] is True


def test_nobody_sets_it_by_editing_the_account(server) -> None:
    user = _user(server)

    refused = _edit(server, user.jwt, email_verified_at="2026-01-01T00:00:00Z")

    assert refused.status_code == 403, refused.text
    assert _me(server, user.jwt)["email_verified"] is False


def test_is_email_verified_names_the_proved_address_only(server) -> None:
    """The one comparison the invitation vouching (SF Logic) reads: set,
    and for exactly the account's current address."""
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Auth import UserModel
    from zephyrex.logic.BLL_Auth.email_verified import (
        email_is_verified_for,
        is_email_verified,
    )

    registry = server.app.state.model_registry
    user = _user(server)
    UserDB = UserModel.DB(registry.DB.manager.Base)

    def row() -> Any:
        return UserDB.get(
            requester_id=env("ROOT_ID"), model_registry=registry, id=user.id
        )

    assert not is_email_verified(row(), user.email)
    mark_email_verified(user.id, user.email, registry)
    assert is_email_verified(row(), user.email.upper())
    assert not is_email_verified(row(), "someone-else@example.com")
    assert email_is_verified_for(user.id, user.email, registry)
    assert not email_is_verified_for(user.id, "someone-else@example.com", registry)

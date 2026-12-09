# SPDX-License-Identifier: AGPL-3.0-or-later
"""Accounts a sign-in consumer makes keep emails and usernames one namespace.

Login matches an identifier against every user's email or username, so
``register`` and ``create`` refuse an email another live user signs in by.
The consumers (SAML, X.509, proxy-auth, forward-auth, LDAP, magic link)
used to write the user row straight through the table, checking only for
an account with the same email. An asserted email equal to someone's
username was accepted, and a login by it then matched two users, which
locked the username's owner out. ``UserManager.store_external`` (and
``provision_external``, which every consumer that registers by mode goes
through) refuses it with 409, as registration does."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager, UserModel
from zephyrex.testing.factories import create_user


def _with_username(server: Any, username: str) -> Any:
    registry = server.app.state.model_registry
    user = create_user(server)
    UserManager.as_root(registry).update(user.id, username=username)
    return user


def _accounts_with_email(registry: Any, email: str) -> list:
    UserDB = UserModel.DB(registry.DB.manager.Base)
    return list(
        UserDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[UserDB.email == email],
        )
    )


def test_an_email_that_is_someones_username_is_refused(server: Any) -> None:
    registry = server.app.state.model_registry
    taken = f"taken-{uuid.uuid4().hex[:8]}@example.com"
    # A username may not look like an email, so the clash is the other way:
    # an asserted email lowercases to a username only through a username
    # stored before that rule. Write one straight to the table, as such a
    # legacy row is.
    owner = create_user(server)
    UserDB = UserModel.DB(registry.DB.manager.Base)
    UserDB.update(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        id=owner.id,
        new_properties={"username": taken.upper()},
    )
    with pytest.raises(HTTPException) as refused:
        UserManager.provision_external(
            registry, email=taken, method="saml", display_name="someone"
        )
    assert refused.value.status_code == 409
    assert _accounts_with_email(registry, taken) == []


def test_an_email_that_is_someones_email_is_refused(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    with pytest.raises(HTTPException) as refused:
        UserManager.store_external(registry, email=str(owner.email).upper())
    assert refused.value.status_code == 409


def test_a_free_email_gets_an_account_stored_normalized(server: Any) -> None:
    registry = server.app.state.model_registry
    _with_username(server, f"name{uuid.uuid4().hex[:8]}")
    email = f"New-{uuid.uuid4().hex[:8]}@Example.com"
    user = UserManager.provision_external(
        registry, email=email, method="saml", display_name="New"
    )
    assert user.email == email.lower()
    assert user.display_name == "New"


def test_no_email_gets_an_account_without_one(server: Any) -> None:
    registry = server.app.state.model_registry
    user = UserManager.provision_external(
        registry, email=None, method="saml", display_name="anonymous"
    )
    assert user.email is None


def test_closed_registration_answers_with_the_one_refusal_naming_the_method(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#90: every sign-in that may not make an account answers one 403
    shape (logic/BLL_Auth/admission.py), naming the method."""
    from zephyrex.lib import Environment

    monkeypatch.setenv("REGISTRATION_MODE", "closed")
    monkeypatch.setattr(Environment.settings, "REGISTRATION_MODE", "closed")
    with pytest.raises(HTTPException) as refused:
        UserManager.provision_external(
            server.app.state.model_registry, method="x509", email=None
        )
    assert refused.value.status_code == 403
    assert refused.value.detail == {
        "code": "registration_closed",
        "message": "User registration is currently closed",
        "method": "x509",
    }

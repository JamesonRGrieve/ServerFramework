# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every secret-bearing column is write-only (``Field(exclude=True)``).

The sweep after the credential exposure (SF HTTP's sf-http-09b) found these
columns readable, or kept off GraphQL only by a name list in the schema
builder (SECRET_FIELD_NAMES, now retired). Write-only is the one marker
both API surfaces honour: REST answers a model's dump, which omits the
field, and GraphQL builds no field (nor filter) for it. In-process readers
keep the attribute: a login reads the hash from the row, a token check
from the DTO.

``UserCredentialRoutes_test`` checks the GraphQL schema end to end."""

import importlib
from typing import Any, List, Tuple

import pytest

# (module, model, field): the sweep's columns, by the model that declares them.
SECRET_FIELDS: List[Tuple[str, str, str]] = [
    ("zephyrex.logic.BLL_Auth.user", "UserCredentialModel", "password_hash"),
    ("zephyrex.logic.BLL_Auth.user", "UserCredentialModel", "password_salt"),
    # Magic-link tokens and device pairings take these from the mixin.
    ("zephyrex.logic.BLL_Auth._shared", "OneTimeTokenMixin", "code_hash"),
    ("zephyrex.logic.BLL_Auth._shared", "OneTimeTokenMixin", "code_salt"),
    ("zephyrex.logic.BLL_Auth._shared", "OneTimeTokenMixin", "code_fingerprint"),
    (
        "zephyrex.extensions.auth_magic_link.BLL_Auth_MagicLink",
        "AuthMagicLinkTokenModel",
        "code_hash",
    ),
    (
        "zephyrex.extensions.auth_mfa.BLL_Auth_MFA",
        "MultifactorEmailCodeModel",
        "code_fingerprint",
    ),
    (
        "zephyrex.extensions.auth_email_verification.BLL_Auth_EmailVerification",
        "EmailVerificationTokenModel",
        "code_hash",
    ),
    (
        "zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing",
        "DevicePairingRequestModel",
        "code_fingerprint",
    ),
    (
        "zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing",
        "DevicePairingRequestModel",
        "binding_hash",
    ),
    (
        "zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer",
        "OAuthLoginStateModel",
        "state_hash",
    ),
    (
        "zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer",
        "OAuthLoginStateModel",
        "binding_hash",
    ),
    (
        "zephyrex.extensions.radius_consumer.BLL_RADIUSConsumer",
        "RadiusChallengeModel",
        "token_hash",
    ),
    (
        "zephyrex.extensions.webauthn_consumer.BLL_WebAuthnConsumer",
        "WebAuthnCeremonyModel",
        "binding",
    ),
    (
        "zephyrex.extensions.saml_consumer.BLL_SAMLConsumer",
        "SamlAuthnRequestModel",
        "browser_key_hash",
    ),
    ("zephyrex.extensions.calendar.BLL_Calendar", "CalendarAccountModel", "secret"),
    (
        "zephyrex.extensions.oauth_provider.BLL_OAuthProvider",
        "OauthAuthorizationCodeModel",
        "code_hash",
    ),
    (
        "zephyrex.extensions.oauth_provider.BLL_OAuthProvider",
        "OauthTokenModel",
        "token_hash",
    ),
]


def _model(module: str, name: str) -> Any:
    return getattr(importlib.import_module(module), name)


def _ids() -> List[str]:
    return [f"{name}.{field}" for _, name, field in SECRET_FIELDS]


@pytest.mark.security
@pytest.mark.parametrize("module,name,field", SECRET_FIELDS, ids=_ids())
def test_a_secret_field_is_write_only(module: str, name: str, field: str) -> None:
    model = _model(module, name)
    assert model.model_fields[field].exclude is True


@pytest.mark.security
@pytest.mark.parametrize("module,name,field", SECRET_FIELDS, ids=_ids())
def test_a_secret_is_in_no_dump_but_readable_in_process(
    module: str, name: str, field: str
) -> None:
    """A dump (what REST answers, and the entity cache keeps) has no secret;
    the attribute, which in-process readers use, still holds it."""
    model = _model(module, name)
    row = model.model_construct(**{field: "a-secret-value"})
    assert field not in row.model_dump()
    assert field not in row.model_dump(mode="json")
    assert "a-secret-value" not in row.model_dump_json()
    assert getattr(row, field) == "a-secret-value"

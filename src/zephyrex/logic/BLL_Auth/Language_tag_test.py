# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's ``language`` is a BCP 47 tag, written in canonical case.

It was free text: anything was stored, and a client's language picker could
not match what it read back. Create and Update now take None (clearing the
language) or a well-formed tag of the common subset
(language[-script][-region][-variant...]), at most 35 characters, stored in
canonical case; anything else is a 422. Stored values are not re-checked."""

from typing import Any, Dict

import pytest
from pydantic import ValidationError

from zephyrex.lib.Preconditions import entity_etag
from zephyrex.logic.BLL_Auth.user import UserModel
from zephyrex.testing.factories import create_user

VALID = {
    "en": "en",
    "EN": "en",
    "en-CA": "en-CA",
    "EN-ca": "en-CA",
    "fr-ca": "fr-CA",
    "zh-hant-tw": "zh-Hant-TW",
    "ZH-HANT": "zh-Hant",
    "es-419": "es-419",
    "sl-ROZAJ": "sl-rozaj",
    "de-CH-1996": "de-CH-1996",
    "yue": "yue",
}
INVALID = [
    "",
    "e",
    "english",
    "en_CA",
    "en-",
    "-en",
    "en--CA",
    "en-C",
    "en-CA-",
    "en CA",
    "1n",
    "en-x-private",
    "en-u-ca-gregory",
    "en-ÇA",
    "en-CA\n",
    "en-" + "-".join(["abcde"] * 6),  # well-formed, but over 35 characters
]


@pytest.mark.parametrize("given,canonical", sorted(VALID.items()))
def test_a_valid_tag_is_kept_in_canonical_case(given: str, canonical: str) -> None:
    from zephyrex.logic.BLL_Auth.user import normalize_language_tag

    assert normalize_language_tag(given) == canonical
    assert UserModel.Update(language=given).language == canonical
    assert (
        UserModel.Create(email="someone@example.com", language=given).language
        == canonical
    )


@pytest.mark.parametrize("given", INVALID)
def test_an_invalid_tag_is_refused(given: str) -> None:
    from zephyrex.logic.BLL_Auth.user import normalize_language_tag

    with pytest.raises(ValueError):
        normalize_language_tag(given)
    with pytest.raises(ValidationError):
        UserModel.Update(language=given)
    with pytest.raises(ValidationError):
        UserModel.Create(email="someone@example.com", language=given)


def test_none_clears_the_language() -> None:
    from zephyrex.logic.BLL_Auth.user import normalize_language_tag

    assert normalize_language_tag(None) is None
    assert UserModel.Update(language=None).language is None
    assert "language" not in UserModel.Update().model_dump(exclude_unset=True)


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _me(server: Any, user: Any) -> Dict[str, Any]:
    response = server.get("/v1/user", headers=_headers(user))
    assert response.status_code == 200, response.text
    me: Dict[str, Any] = response.json()["user"]
    return me


def _put_language(server: Any, user: Any, language: Any) -> Any:
    """PUT /v1/user, with the If-Match a profile write requires."""
    etag = entity_etag(_me(server, user))
    assert etag is not None
    return server.put(
        "/v1/user",
        json={"user": {"language": language}},
        headers={**_headers(user), "If-Match": etag},
    )


def _language_of(server: Any, user: Any) -> Any:
    return _me(server, user)["language"]


def test_over_rest_a_tag_is_stored_canonical_a_bad_one_is_422(server) -> None:
    user = create_user(server)

    stored = _put_language(server, user, "EN-ca")
    assert stored.status_code == 200, stored.text
    assert _language_of(server, user) == "en-CA"

    refused = _put_language(server, user, "en_CA")
    assert refused.status_code == 422, refused.text
    assert _language_of(server, user) == "en-CA"  # unchanged

    cleared = _put_language(server, user, None)
    assert cleared.status_code == 200, cleared.text
    assert _language_of(server, user) is None

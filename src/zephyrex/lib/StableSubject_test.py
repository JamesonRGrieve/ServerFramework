# SPDX-License-Identifier: AGPL-3.0-or-later
"""Only never-reassigned identifiers key a linked account."""

from typing import Optional

import pytest

from zephyrex.lib.StableSubject import (
    NAMEID_FORMAT_PERSISTENT,
    is_stable_attribute,
    is_stable_name_id_format,
)


@pytest.mark.parametrize(
    "name",
    ["entryUUID", "OBJECTGUID", "nsuniqueid", "employeeNumber", "pairwise-id"],
)
def test_stable_id_attributes_match_without_regard_to_case(name: str) -> None:
    assert is_stable_attribute(name)


@pytest.mark.parametrize("name", ["mail", "uid", "cn", "email", "", None])
def test_a_reassignable_attribute_is_not_stable(name: Optional[str]) -> None:
    assert not is_stable_attribute(name)


def test_only_a_persistent_name_id_is_stable() -> None:
    assert is_stable_name_id_format(NAMEID_FORMAT_PERSISTENT)
    for name_id_format in (
        "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
        "urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified",
        "urn:oasis:names:tc:SAML:2.0:nameid-format:transient",
        None,
    ):
        assert not is_stable_name_id_format(name_id_format)

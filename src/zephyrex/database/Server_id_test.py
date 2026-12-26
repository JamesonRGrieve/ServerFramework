# SPDX-License-Identifier: AGPL-3.0-or-later
"""``is_server_id`` is the one spelling of "ROOT or SYSTEM" (#125): it
answers as ``is_root_id(x) or is_system_id(x)`` did at every call site,
TEMPLATE and ordinary users included."""

import uuid

import pytest

from zephyrex.database.StaticPermissions import (
    is_root_id,
    is_server_id,
    is_system_id,
)
from zephyrex.lib.Environment import env


@pytest.mark.parametrize(
    "who", ["ROOT_ID", "SYSTEM_ID", "TEMPLATE_ID", "user", "empty"]
)
def test_is_server_id_matches_root_or_system(who: str) -> None:
    plain = {"user": str(uuid.uuid4()), "empty": ""}
    user_id = plain[who] if who in plain else env(who)
    assert is_server_id(user_id) == (is_root_id(user_id) or is_system_id(user_id))
    assert is_server_id(user_id) == (who in ("ROOT_ID", "SYSTEM_ID"))

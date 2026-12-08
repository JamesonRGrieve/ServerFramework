# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's own preference is set by that user, or by the server.

Regression (ext audit S3): ``MetadataManager.set_preference`` wrote a user's
preference through a manager made with ``requester_id=user_id``, whoever was
asking, so any caller holding a manager wrote in another user's name, as
that user. Now only the user, ROOT or SYSTEM may; anyone else gets the
answer for a user who is not there, and nothing is written."""

from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.metadata.BLL_Metadata import MetadataManager
from zephyrex.extensions.metadata.EXT_Metadata import MetadataExtension
from zephyrex.lib.Environment import env

KEY = "theme"


class TestPreferenceOwner(ExtensionServerMixin):
    extension_class = MetadataExtension

    @staticmethod
    def _as(server: Any, requester_id: str) -> MetadataManager:
        return MetadataManager(
            requester_id=requester_id,
            model_registry=server.app.state.model_registry,
        )

    def test_a_user_sets_their_own(self, server, admin_a):
        mine = self._as(server, admin_a.id)
        assert mine.set_preference(KEY, "dark", user_id=admin_a.id)["value"] == "dark"
        assert mine.get_preference(KEY, user_id=admin_a.id) == "dark"

    def test_no_one_else_writes_in_their_name(self, server, admin_a, admin_b):
        theirs = self._as(server, admin_b.id)
        with pytest.raises(HTTPException) as refused:
            theirs.set_preference(KEY, "pink", user_id=admin_a.id)
        assert refused.value.status_code == 404
        root = self._as(server, env("ROOT_ID"))
        assert root.get_preference(KEY, user_id=admin_a.id) != "pink"

    def test_the_server_may(self, server, user_b):
        root = self._as(server, env("ROOT_ID"))
        assert root.set_preference(KEY, "light", user_id=user_b.id)["value"] == "light"

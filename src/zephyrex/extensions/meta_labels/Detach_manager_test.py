# SPDX-License-Identifier: AGPL-3.0-or-later
"""A detach removes its link through the link manager.

Regression (ext audit N3): DELETE /v1/labels/{label}/attach/{type}/{id}
deleted the link row through its DB class, so the manager's checks and the
hooks bound to it (audit, change feed, anything an extension hooks onto
LabelLinkManager.delete) never ran for a detach, only for DELETE
/v1/label-links/{id}."""

import uuid
from typing import Any, Dict, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.meta_labels.BLL_Meta_Labels import LabelLinkManager
from zephyrex.extensions.meta_labels.EXT_Meta_Labels import EXT_Meta_Labels
from zephyrex.testing.factories import create_team


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestDetachThroughTheManager(ExtensionServerMixin):
    extension_class = EXT_Meta_Labels

    def test_a_detach_deletes_through_the_link_manager(
        self, server, admin_a, monkeypatch
    ) -> None:
        headers = auth(admin_a)
        team = create_team(server, admin_a.id, name=f"Detach {uuid.uuid4().hex[:8]}")
        made = server.post(
            "/v1/labels",
            json={"label": {"name": f"detach {uuid.uuid4().hex[:8]}"}},
            headers=headers,
        )
        assert made.status_code == 201, made.text
        label_id = made.json()["label"]["id"]
        url = f"/v1/labels/{label_id}/attach/team/{team.id}"
        attached = server.post(url, json={}, headers=headers)
        assert attached.status_code in (200, 201), attached.text

        deleted: List[str] = []
        original = LabelLinkManager.delete

        def spied(manager: Any, *args: Any, **kwargs: Any) -> Any:
            deleted.append(kwargs.get("id") or args[0])
            return original(manager, *args, **kwargs)

        monkeypatch.setattr(LabelLinkManager, "delete", spied)
        detached = server.delete(url, headers={**headers, "If-Match": "*"})
        assert detached.status_code == 200, detached.text
        assert detached.json()["detached"] is True
        assert deleted == [attached.json()["link_id"]]

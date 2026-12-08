# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who may label what, against a real server (a team is the labelled record).

Regression (ext audit S1): POST /v1/labels/{label}/attach/{type}/{id} checked
only that the label was visible, never the record, so anyone could label any
record id, one they couldn't see included; the generic POST /v1/label-links
checked nothing, not even the label, and ``label_id`` had no foreign key. A
link now needs a label its maker can read and a record its maker can edit,
by either route; anything else is the same 404 as for nothing there."""

import uuid
from typing import Any, Dict

import pytest
from sqlalchemy import inspect as sa_inspect

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.meta_labels.EXT_Meta_Labels import EXT_Meta_Labels
from zephyrex.lib.Environment import env
from zephyrex.lib.RecordTarget import can_edit, can_view
from zephyrex.testing.apps import boot_alone
from zephyrex.testing.factories import add_user_to_team, create_team


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestWhoMayLabel(ExtensionServerMixin):
    extension_class = EXT_Meta_Labels

    @pytest.fixture
    def city(self, server: Any, admin_a: Any, user_b: Any) -> str:
        """admin_a's team, user_b a member. Members edit the team; through it
        user_b views admin_a's own user record, which only admin_a edits."""
        team = create_team(server, admin_a.id, name=f"Vell {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, user_b.id, team.id, env("USER_ROLE_ID"))
        return str(team.id)

    @staticmethod
    def _label(server: Any, user: Any) -> str:
        made = server.post(
            "/v1/labels",
            json={"label": {"name": f"tag-{uuid.uuid4().hex[:8]}"}},
            headers=auth(user),
        )
        assert made.status_code == 201, made.text
        return str(made.json()["label"]["id"])

    @staticmethod
    def _attach(server: Any, user: Any, label: str, kind: str, record: str) -> Any:
        return server.post(
            f"/v1/labels/{label}/attach/{kind}/{record}", json={}, headers=auth(user)
        )

    @staticmethod
    def _link(server: Any, user: Any, label: str, kind: str, record: str) -> Any:
        return server.post(
            "/v1/label-links",
            json={
                "label_link": {
                    "label_id": label,
                    "target_type": kind,
                    "target_id": record,
                }
            },
            headers=auth(user),
        )

    def test_an_editor_labels_their_record(self, server, admin_a, city):
        label = self._label(server, admin_a)
        attached = self._attach(server, admin_a, label, "team", city)
        assert attached.status_code in (200, 201), attached.text
        again = self._attach(server, admin_a, label, "team", city)
        assert again.json()["link_id"] == attached.json()["link_id"]

    def test_a_viewer_who_cannot_edit_cannot_label(self, server, admin_a, user_b, city):
        label = self._label(server, user_b)
        person = str(admin_a.id)
        # A teammate may view the person's record (the rule labelling checks
        # against), only the person may edit it.
        registry = server.app.state.model_registry
        assert can_view(registry, user_b.id, "user", person)
        assert not can_edit(registry, user_b.id, "user", person)
        refused = self._attach(server, user_b, label, "user", person)
        assert refused.status_code == 404, refused.text
        assert self._link(server, user_b, label, "user", person).status_code == 404
        # A plain member views the team but does not edit it (its admins do),
        # so does not label it either.
        member = self._attach(server, user_b, label, "team", city)
        assert not can_edit(registry, user_b.id, "team", city)
        assert member.status_code == 404, member.text

    def test_an_outsider_gets_the_answer_for_no_record(self, server, admin_b, city):
        label = self._label(server, admin_b)
        theirs = self._attach(server, admin_b, label, "team", city)
        nowhere = self._attach(server, admin_b, label, "team", str(uuid.uuid4()))
        assert theirs.status_code == nowhere.status_code == 404, theirs.text
        assert theirs.text == nowhere.text
        assert self._link(server, admin_b, label, "team", city).status_code == 404

    def test_a_link_needs_a_label_its_maker_can_read(
        self, server, admin_a, admin_b, city
    ):
        """The generic route took any label id, one that doesn't exist or
        someone else's."""
        mine = self._label(server, admin_a)
        theirs = self._label(server, admin_b)
        assert self._link(server, admin_a, theirs, "team", city).status_code == 404
        made_up = self._link(server, admin_a, str(uuid.uuid4()), "team", city)
        assert made_up.status_code == 404, made_up.text
        assert self._link(server, admin_a, mine, "team", city).status_code == 201

    def test_a_record_type_nothing_serves_is_a_422(self, server, admin_a):
        label = self._label(server, admin_a)
        unknown = self._attach(server, admin_a, label, "no_such_thing", "1")
        assert unknown.status_code == 422, unknown.text
        assert self._link(server, admin_a, label, "no_such_thing", "1").status_code == (
            422
        )


def test_the_migrated_link_table_keys_its_label(tmp_path):
    """Migrations, not the model, make the table in staging and production:
    they must key ``label_id`` to ``labels`` too."""
    with boot_alone("meta_labels", tmp_path, "labelfk", migrated_only=True) as db:
        keys = sa_inspect(db._setup_engine).get_foreign_keys("label_links")
    assert any(
        key["referred_table"] == "labels" and key["constrained_columns"] == ["label_id"]
        for key in keys
    ), keys

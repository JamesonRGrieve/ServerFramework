# SPDX-License-Identifier: AGPL-3.0-or-later
"""An action on an agreement names the agreement as the client read it.

Each route's If-Match is the agreement's version, checked before anything
is written: a party confirms only terms they have seen, and a term changed
or removed, a party taken out or the agreement deleted from a stale view is
412 with the agreement as it stands, with nothing written. (The path's id
alone bound If-Match to the agreement's own row, which confirm and the term
routes never write first, so a stale version was accepted.)"""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.agreements.EXT_Agreements import EXT_Agreements
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _as_read(entry: Dict[str, Any]) -> str:
    """The If-Match a client sends for the agreement it holds."""
    return f'"{entry["updated_at"]}"'


class TestAStaleAgreementWritesNothing(ExtensionServerMixin):
    extension_class = EXT_Agreements

    @staticmethod
    def _headers(user: Any, if_match: str | None = None) -> Dict[str, str]:
        headers = {"Authorization": f"Bearer {user.jwt}"}
        if if_match is not None:
            headers["If-Match"] = if_match
        return headers

    @pytest.fixture(scope="class")
    def people(self, server) -> Dict[str, Any]:
        owner, alex, sam = (create_user(server) for _ in range(3))
        team = create_team(server, owner.id, name=f"Flat {uuid.uuid4().hex[:8]}")
        for member in (alex, sam):
            add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        return {"owner": owner, "alex": alex, "sam": sam}

    def _agreement(self, server, people) -> Dict[str, Any]:
        """An agreement of the owner's with alex and sam and one term."""
        started = server.post(
            "/v1/agreements",
            json={
                "title": "Flat",
                "party_user_ids": [people["alex"].id, people["sam"].id],
            },
            headers=self._headers(people["owner"]),
        )
        assert started.status_code in (200, 201), started.text
        added = server.post(
            f"/v1/agreements/{started.json()['id']}/terms",
            json={"text": "Quiet after eleven"},
            headers=self._headers(people["owner"]),
        )
        assert added.status_code == 200, added.text
        return dict(added.json())

    def _changed_behind(self, server, people, held: Dict[str, Any]) -> Dict[str, Any]:
        """The owner rewords the term after ``held`` was read."""
        term = held["terms"][0]
        changed = server.post(
            f"/v1/agreements/terms/{term['id']}",
            json={"text": "Quiet after ten"},
            headers=self._headers(people["owner"], _as_read(held)),
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["updated_at"] != held["updated_at"]
        return dict(changed.json())

    def _now(self, server, user, agreement_id: str) -> Dict[str, Any]:
        mine = server.get("/v1/agreements/mine", headers=self._headers(user))
        assert mine.status_code == 200, mine.text
        (found,) = [a for a in mine.json()["agreements"] if a["id"] == agreement_id]
        return dict(found)

    def _refused(self, response, current: Dict[str, Any]) -> None:
        assert response.status_code == 412, response.text
        assert response.json()["current"]["version"] == current["version"]

    def test_a_party_confirms_only_the_terms_they_read(self, server, people):
        held = self._agreement(server, people)
        current = self._changed_behind(server, people, held)
        stale = server.post(
            f"/v1/agreements/{held['id']}/confirm",
            json={},
            headers=self._headers(people["alex"], _as_read(held)),
        )
        self._refused(stale, current)
        assert stale.json()["current"]["terms"][0]["text"] == "Quiet after ten"
        now = self._now(server, people["alex"], held["id"])
        (alex,) = [p for p in now["parties"] if p["user_id"] == people["alex"].id]
        assert alex["confirmed_version"] is None
        fresh = server.post(
            f"/v1/agreements/{held['id']}/confirm",
            json={},
            headers=self._headers(people["alex"], _as_read(current)),
        )
        assert fresh.status_code == 200, fresh.text

    def test_a_stale_delete_leaves_the_agreement_whole(self, server, people):
        held = self._agreement(server, people)
        current = self._changed_behind(server, people, held)
        stale = server.post(
            f"/v1/agreements/{held['id']}/remove",
            json={},
            headers=self._headers(people["owner"], _as_read(held)),
        )
        self._refused(stale, current)
        now = self._now(server, people["owner"], held["id"])
        assert len(now["parties"]) == 3
        assert [t["text"] for t in now["terms"]] == ["Quiet after ten"]

    def test_a_stale_term_change_or_removal_writes_nothing(self, server, people):
        held = self._agreement(server, people)
        current = self._changed_behind(server, people, held)
        term_id = held["terms"][0]["id"]
        reworded = server.post(
            f"/v1/agreements/terms/{term_id}",
            json={"text": "No noise at all"},
            headers=self._headers(people["alex"], _as_read(held)),
        )
        self._refused(reworded, current)
        removed = server.post(
            f"/v1/agreements/terms/{term_id}/remove",
            json={},
            headers=self._headers(people["alex"], _as_read(held)),
        )
        self._refused(removed, current)
        now = self._now(server, people["alex"], held["id"])
        assert [t["text"] for t in now["terms"]] == ["Quiet after ten"]
        assert now["version"] == current["version"]

    def test_a_stale_view_takes_no_one_out(self, server, people):
        held = self._agreement(server, people)
        current = self._changed_behind(server, people, held)
        taken_out = server.post(
            f"/v1/agreements/{held['id']}/parties/remove",
            json={"user_id": people["sam"].id},
            headers=self._headers(people["owner"], _as_read(held)),
        )
        self._refused(taken_out, current)
        now = self._now(server, people["owner"], held["id"])
        assert people["sam"].id in {p["user_id"] for p in now["parties"]}

    def test_set_22_accepts_a_confirmation_without_if_match_and_warns(
        self, server, people, monkeypatch
    ):
        """For set 22 (deployed clients send none) a confirmation without
        If-Match applies, with a deprecation warning once per process."""
        import zephyrex.extensions.agreements.BLL_Agreements as bll

        warned: list[str] = []
        monkeypatch.setattr(bll, "CONFIRM_REQUIRES_IF_MATCH", False)
        monkeypatch.setattr(bll, "_warned_unnamed_confirm", False)
        monkeypatch.setattr(
            bll.logger, "warning", lambda message, *a, **k: warned.append(message)
        )
        held = self._agreement(server, people)
        for who in ("alex", "sam"):
            confirmed = server.post(
                f"/v1/agreements/{held['id']}/confirm",
                json={},
                headers=self._headers(people[who]),
            )
            assert confirmed.status_code == 200, confirmed.text
        assert [m for m in warned if "DEPRECATED" in m] == [warned[0]]
        assert len([m for m in warned if "DEPRECATED" in m]) == 1

    def test_a_confirmation_names_the_version_read(self, server, people, monkeypatch):
        """From set 23 confirming means only the version the party read:
        without an If-Match it is 428 and the party stays unconfirmed."""
        import zephyrex.extensions.agreements.BLL_Agreements as bll

        monkeypatch.setattr(bll, "CONFIRM_REQUIRES_IF_MATCH", True)
        held = self._agreement(server, people)
        unnamed = server.post(
            f"/v1/agreements/{held['id']}/confirm",
            json={},
            headers=self._headers(people["alex"]),
        )
        assert unnamed.status_code == 428, unnamed.text
        now = self._now(server, people["alex"], held["id"])
        (alex,) = [p for p in now["parties"] if p["user_id"] == people["alex"].id]
        assert alex["confirmed_version"] is None

    def test_any_other_action_without_if_match_still_applies(self, server, people):
        """Every other action POST is held only to an If-Match it sends."""
        held = self._agreement(server, people)
        self._changed_behind(server, people, held)
        added = server.post(
            f"/v1/agreements/{held['id']}/terms",
            json={"text": "Bins out on Sunday"},
            headers=self._headers(people["alex"]),
        )
        assert added.status_code == 200, added.text

    def test_a_remove_stopped_part_way_is_finished_by_removing_again(
        self, server, people, model_registry, monkeypatch
    ):
        """The agreement row goes first; if the erase stops after it, its
        owner removing it again deletes the terms and parties left."""
        import zephyrex.extensions.agreements.BLL_Agreements as bll
        from zephyrex.extensions.agreements.BLL_Agreements import (
            AgreementPartyModel,
            AgreementTermModel,
        )
        from zephyrex.logic.RootAccess import live_rows

        held = self._agreement(server, people)
        real = bll.root_delete
        calls = {"n": 0}

        def stops_after_the_agreement(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("the erase stopped here")
            return real(*args, **kwargs)

        monkeypatch.setattr(bll, "root_delete", stops_after_the_agreement)
        # The client either re-raises the server's error or, where the
        # resource layer answers it, gets the 500.
        try:
            stopped = server.post(
                f"/v1/agreements/{held['id']}/remove",
                json={},
                headers=self._headers(people["owner"], _as_read(held)),
            )
        except RuntimeError:
            pass
        else:
            assert stopped.status_code == 500, stopped.text
        monkeypatch.setattr(bll, "root_delete", real)

        def left(model: Any) -> int:
            return len(
                live_rows(
                    model,
                    model_registry,
                    where=lambda db: [db.agreement_id == held["id"]],
                )
            )

        assert left(AgreementTermModel) == 1 and left(AgreementPartyModel) == 3
        stranger = server.post(
            f"/v1/agreements/{held['id']}/remove",
            json={},
            headers=self._headers(people["alex"]),
        )
        assert stranger.status_code == 404, stranger.text
        again = server.post(
            f"/v1/agreements/{held['id']}/remove",
            json={},
            headers=self._headers(people["owner"]),
        )
        assert again.status_code == 200, again.text
        assert left(AgreementTermModel) == 0 and left(AgreementPartyModel) == 0

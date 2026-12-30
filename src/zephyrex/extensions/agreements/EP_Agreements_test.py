# SPDX-License-Identifier: AGPL-3.0-or-later
"""Agreements against a real server: only the people in one see it; any of
them writes it; a change to its terms asks everyone to confirm again; only
its owner adds people or deletes it, and anyone may leave."""

import uuid
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.agreements.BLL_Agreements import (
    DEFAULT_TERM_KINDS,
    in_effect,
    register_term_kinds,
    term_kinds,
)
from zephyrex.extensions.agreements.EXT_Agreements import EXT_Agreements
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


@pytest.fixture
def house_rules():
    register_term_kinds(("clause", "rule", "rule", " "))
    yield
    register_term_kinds(DEFAULT_TERM_KINDS)


def test_an_app_names_its_kinds_of_term(house_rules):
    assert term_kinds() == ("clause", "rule")
    with pytest.raises(ValueError):
        register_term_kinds([" "])


def test_in_effect_needs_everyone_on_this_version():
    party = lambda v: SimpleNamespace(confirmed_version=v)  # noqa: E731
    assert in_effect(2, [party(2), party(2)])
    assert not in_effect(2, [party(2), party(1)])
    assert not in_effect(2, [party(2), party(None)])
    assert not in_effect(1, [])


class TestAgreements(ExtensionServerMixin):
    extension_class = EXT_Agreements

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    def _start(self, server, owner, *others) -> Dict[str, Any]:
        response = server.post(
            "/v1/agreements",
            json={
                "title": "Us",
                "revisit_on": "2027-01-01",
                "party_user_ids": [o.id for o in others],
            },
            headers=self._headers(owner),
        )
        assert response.status_code in (200, 201), response.text
        made: Dict[str, Any] = response.json()
        return made

    @pytest.fixture(scope="class")
    def people(self, server) -> Dict[str, Any]:
        owner, alex, sam, stranger = (create_user(server) for _ in range(4))
        # The household shares a team, so each can name the others; the
        # stranger is in none of theirs.
        team = create_team(server, owner.id, name=f"Household {uuid.uuid4().hex[:8]}")
        for member in (alex, sam):
            add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        return {"owner": owner, "alex": alex, "sam": sam, "stranger": stranger}

    def test_no_one_is_put_in_an_agreement_by_a_stranger(self, server, people):
        owner, stranger = people["owner"], people["stranger"]
        before = server.get("/v1/agreements/mine", headers=self._headers(owner))
        for unseen in (stranger.id, str(uuid.uuid4())):
            started = server.post(
                "/v1/agreements",
                json={
                    "title": "Sneaky",
                    "revisit_on": "2027-01-01",
                    "party_user_ids": [people["alex"].id, unseen],
                },
                headers=self._headers(owner),
            )
            assert started.status_code == 404, started.text
        # A refused start leaves nothing behind, for the owner or the stranger.
        after = server.get("/v1/agreements/mine", headers=self._headers(owner))
        assert after.json() == before.json()
        theirs = server.get("/v1/agreements/mine", headers=self._headers(stranger))
        assert theirs.json()["agreements"] == []

        made = self._start(server, owner, people["alex"])
        for unseen in (stranger.id, str(uuid.uuid4())):
            added = server.post(
                f"/v1/agreements/{made['id']}/parties",
                json={"user_id": unseen},
                headers=self._headers(owner),
            )
            assert added.status_code == 404, added.text
        shown = server.get("/v1/agreements/mine", headers=self._headers(owner))
        entry = next(a for a in shown.json()["agreements"] if a["id"] == made["id"])
        assert len(entry["parties"]) == 2

    def test_mine_reads_parties_and_terms_once_however_many(self, server) -> None:
        """/mine reads every agreement's parties and terms in one read each,
        not one per agreement, and each agreement still shows its own."""
        import re

        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        from zephyrex.extensions.agreements.BLL_Agreements import (
            AgreementPartyModel,
            AgreementTermModel,
        )

        base = server.app.state.model_registry.DB.manager.Base
        tables = {
            "parties": AgreementPartyModel.DB(base).__tablename__,
            "terms": AgreementTermModel.DB(base).__tablename__,
        }
        patterns = {
            key: re.compile(rf"\bfrom\s+\"?{name}\"?\b") for key, name in tables.items()
        }
        owner, partner = create_user(server), create_user(server)
        team = create_team(server, owner.id, name=f"Pair {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, partner.id, team.id, env("USER_ROLE_ID"))

        def reads() -> Dict[str, int]:
            seen = {key: 0 for key in patterns}

            def before(conn, cursor, statement, parameters, context, many):
                lowered = statement.lower().strip()
                if lowered.startswith("select"):
                    for key, pattern in patterns.items():
                        if pattern.search(lowered):
                            seen[key] += 1

            event.listen(Engine, "before_cursor_execute", before)
            try:
                mine = server.get("/v1/agreements/mine", headers=self._headers(owner))
            finally:
                event.remove(Engine, "before_cursor_execute", before)
            assert mine.status_code == 200, mine.text
            for entry in mine.json()["agreements"]:
                assert [t["text"] for t in entry["terms"]] == [f"Term {entry['title']}"]
                assert {p["user_id"] for p in entry["parties"]} == {
                    str(owner.id),
                    str(partner.id),
                }
            return seen

        def add(n: int) -> None:
            for _ in range(n):
                title = f"A{uuid.uuid4().hex[:6]}"
                started = server.post(
                    "/v1/agreements",
                    json={
                        "title": title,
                        "revisit_on": "2027-01-01",
                        "party_user_ids": [partner.id],
                    },
                    headers=self._headers(owner),
                )
                assert started.status_code in (200, 201), started.text
                made = started.json()
                term = server.post(
                    f"/v1/agreements/{made['id']}/terms",
                    json={"text": f"Term {title}"},
                    headers=self._headers(owner),
                )
                assert term.status_code == 200, term.text

        add(1)
        one = reads()
        add(5)
        six = reads()
        assert one == six, (one, six)
        assert all(count >= 1 for count in six.values()), six

    def test_only_the_people_in_it_see_it(self, server, people):
        made = self._start(server, people["owner"], people["alex"])
        assert [p["user_id"] for p in made["parties"]] == [
            people["owner"].id,
            people["alex"].id,
        ]
        assert made["owner_id"] == people["owner"].id
        for who, sees in (("owner", True), ("alex", True), ("stranger", False)):
            mine = server.get("/v1/agreements/mine", headers=self._headers(people[who]))
            assert mine.status_code == 200, mine.text
            ids = [a["id"] for a in mine.json()["agreements"]]
            assert (made["id"] in ids) is sees
        sneak = server.post(
            f"/v1/agreements/{made['id']}/terms",
            json={"text": "Mine now"},
            headers=self._headers(people["stranger"]),
        )
        assert sneak.status_code == 404, sneak.text

    def test_a_term_is_of_a_kind_the_app_names(self, server, people, house_rules):
        made = self._start(server, people["owner"])
        plain = server.post(
            f"/v1/agreements/{made['id']}/terms",
            json={"text": "Quiet after ten"},
            headers=self._headers(people["owner"]),
        )
        assert plain.status_code == 200, plain.text
        assert plain.json()["terms"][0]["kind"] == "clause"
        stray = server.post(
            f"/v1/agreements/{made['id']}/terms",
            json={"kind": "limit", "text": "Quiet after ten"},
            headers=self._headers(people["owner"]),
        )
        assert stray.status_code == 422, stray.text

    def test_a_change_asks_everyone_to_confirm_again(self, server, people, house_rules):
        made = self._start(server, people["owner"], people["alex"])
        added = server.post(
            f"/v1/agreements/{made['id']}/terms",
            json={"kind": "rule", "text": "Dishes done before bed"},
            headers=self._headers(people["alex"]),
        )
        assert added.status_code == 200, added.text
        term = added.json()["terms"][0]
        assert (term["kind"], term["written_by"]) == ("rule", people["alex"].id)
        version = added.json()["version"]
        for who in ("owner", "alex"):
            confirmed = server.post(
                f"/v1/agreements/{made['id']}/confirm",
                json={},
                headers=self._headers(people[who]),
            )
            assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["in_effect"] is True
        reworded = server.post(
            f"/v1/agreements/terms/{term['id']}",
            json={"text": "Dishes done by morning"},
            headers=self._headers(people["owner"]),
        )
        assert reworded.status_code == 200, reworded.text
        body = reworded.json()
        assert body["version"] == version + 1
        assert body["in_effect"] is False
        assert body["terms"][0]["text"] == "Dishes done by morning"
        assert body["terms"][0]["written_by"] == people["owner"].id
        assert [p["confirmed"] for p in body["parties"]] == [False, False]
        same = server.post(
            f"/v1/agreements/terms/{term['id']}",
            json={"text": "Dishes done by morning"},
            headers=self._headers(people["owner"]),
        )
        assert same.json()["version"] == version + 1
        gone = server.post(
            f"/v1/agreements/terms/{term['id']}/remove",
            json={},
            headers=self._headers(people["alex"]),
        )
        assert gone.status_code == 200, gone.text
        assert gone.json()["terms"] == []
        assert gone.json()["version"] == version + 2

    def test_renaming_and_revisiting_leave_confirmations_alone(self, server, people):
        made = self._start(server, people["owner"], people["alex"])
        for who in ("owner", "alex"):
            server.post(
                f"/v1/agreements/{made['id']}/confirm",
                json={},
                headers=self._headers(people[who]),
            )
        changed = server.post(
            f"/v1/agreements/{made['id']}/details",
            json={"title": "Our agreement", "clear_revisit": True},
            headers=self._headers(people["alex"]),
        )
        assert changed.status_code == 200, changed.text
        body = changed.json()
        assert (body["title"], body["revisit_on"], body["in_effect"]) == (
            "Our agreement",
            None,
            True,
        )

    def test_only_the_owner_adds_people_and_deletes_it(self, server, people):
        made = self._start(server, people["owner"], people["alex"])
        refused = server.post(
            f"/v1/agreements/{made['id']}/parties",
            json={"user_id": people["sam"].id},
            headers=self._headers(people["alex"]),
        )
        assert refused.status_code == 403, refused.text
        added = server.post(
            f"/v1/agreements/{made['id']}/parties",
            json={"user_id": people["sam"].id},
            headers=self._headers(people["owner"]),
        )
        assert added.status_code == 200, added.text
        assert len(added.json()["parties"]) == 3
        twice = server.post(
            f"/v1/agreements/{made['id']}/parties",
            json={"user_id": people["sam"].id},
            headers=self._headers(people["owner"]),
        )
        assert twice.status_code == 409, twice.text
        not_theirs = server.post(
            f"/v1/agreements/{made['id']}/remove",
            json={},
            headers=self._headers(people["alex"]),
        )
        assert not_theirs.status_code == 403, not_theirs.text
        deleted = server.post(
            f"/v1/agreements/{made['id']}/remove",
            json={},
            headers=self._headers(people["owner"]),
        )
        assert deleted.status_code == 200, deleted.text
        assert made["id"] not in [a["id"] for a in deleted.json()["agreements"]]
        after = server.get("/v1/agreements/mine", headers=self._headers(people["sam"]))
        assert made["id"] not in [a["id"] for a in after.json()["agreements"]]

    def test_a_delete_that_fails_midway_leaves_the_agreement_whole(
        self, server, people, monkeypatch
    ):
        """The agreement, its terms and its parties go in one unit of work:
        when the last delete (the parties) fails, the agreement and terms
        deleted before it come back."""
        from zephyrex.extensions.agreements import BLL_Agreements as agreements
        from zephyrex.logic.RootAccess import live_rows

        made = self._start(server, people["owner"], people["alex"])
        registry = server.app.state.model_registry
        real_delete = agreements.root_delete

        def fail_on_the_parties(model: Any, *args: Any, **kwargs: Any) -> int:
            if model is agreements.AgreementPartyModel:
                raise RuntimeError("the database went away")
            deleted: int = real_delete(model, *args, **kwargs)
            return deleted

        monkeypatch.setattr(agreements, "root_delete", fail_on_the_parties)
        with pytest.raises(RuntimeError, match="went away"):
            agreements.erase_agreement(made["id"], registry)
        monkeypatch.undo()

        parties = live_rows(
            agreements.AgreementPartyModel,
            registry,
            where=lambda db: [db.agreement_id == made["id"]],
        )
        assert len(parties) == 2
        mine = server.get("/v1/agreements/mine", headers=self._headers(people["alex"]))
        assert made["id"] in [a["id"] for a in mine.json()["agreements"]]

    def test_anyone_may_leave_but_the_owner_deletes_instead(self, server, people):
        made = self._start(server, people["owner"], people["alex"], people["sam"])
        others = server.post(
            f"/v1/agreements/{made['id']}/parties/remove",
            json={"user_id": people["sam"].id},
            headers=self._headers(people["alex"]),
        )
        assert others.status_code == 403, others.text
        left = server.post(
            f"/v1/agreements/{made['id']}/parties/remove",
            json={"user_id": people["alex"].id},
            headers=self._headers(people["alex"]),
        )
        assert left.status_code == 200, left.text
        assert made["id"] not in [a["id"] for a in left.json()["agreements"]]
        owner_leaves = server.post(
            f"/v1/agreements/{made['id']}/parties/remove",
            json={"user_id": people["owner"].id},
            headers=self._headers(people["owner"]),
        )
        assert owner_leaves.status_code == 409, owner_leaves.text


# Query probes (zephyrex.testing.QueryProbes). A probe whose call would add
# rows to an agreement it reads starts a fresh one. mine_route, remove_route
# and remove_party_route answer with every agreement the requester is in, and
# the world's copies are the prober's own: they are asked by someone who is in
# none by then. test_mine_reads_parties_and_terms_once_however_many has the rest.
def _probe_agreement(context: ProbeContext, *parties: Any) -> Dict[str, Any]:
    started = context.server.post(
        "/v1/agreements",
        json={"title": "Probe", "party_user_ids": [p.id for p in parties]},
        headers=context.headers,
    )
    assert started.status_code in (200, 201), started.text
    made: Dict[str, Any] = started.json()
    return made


def _probe_shared(context: ProbeContext) -> Dict[str, Any]:
    if "shared" not in context.extra:
        started = _probe_agreement(context, context.extra["mate"])
        term = context.server.post(
            f"/v1/agreements/{started['id']}/terms",
            json={"text": "Probe term"},
            headers=context.headers,
        )
        assert term.status_code == 200, term.text
        context.extra["shared"] = term.json()
    shared: Dict[str, Any] = context.extra["shared"]
    return shared


def _bystander(context: ProbeContext) -> Dict[str, str]:
    return {"Authorization": f"Bearer {context.extra['bystander'].jwt}"}


def _probe_mine(context: ProbeContext) -> Any:
    return context.server.get("/v1/agreements/mine", headers=_bystander(context))


def _probe_remove(context: ProbeContext) -> Any:
    started = context.server.post(
        "/v1/agreements",
        json={"title": "Probe", "party_user_ids": []},
        headers=_bystander(context),
    )
    assert started.status_code in (200, 201), started.text
    return context.server.post(
        f"/v1/agreements/{started.json()['id']}/remove",
        json={},
        headers=_bystander(context),
    )


def _probe_remove_party(context: ProbeContext) -> Any:
    bystander = context.extra["bystander"]
    return context.server.post(
        f"/v1/agreements/{_probe_agreement(context, bystander)['id']}/parties/remove",
        json={"user_id": bystander.id},
        headers=_bystander(context),
    )


def _probe_start(context: ProbeContext) -> Any:
    return context.server.post(
        "/v1/agreements",
        json={"title": "Probe", "party_user_ids": [context.extra["mate"].id]},
        headers=context.headers,
    )


def _probe_change(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/agreements/{_probe_shared(context)['id']}/details",
        json={"title": f"Probe {uuid.uuid4().hex[:8]}"},
        headers=context.headers,
    )


def _probe_add_party(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/agreements/{_probe_agreement(context)['id']}/parties",
        json={"user_id": context.extra["mate"].id},
        headers=context.headers,
    )


def _probe_add_term(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/agreements/{_probe_agreement(context)['id']}/terms",
        json={"text": "Probe term"},
        headers=context.headers,
    )


def _probe_change_term(context: ProbeContext) -> Any:
    (term,) = _probe_shared(context)["terms"]
    return context.server.post(
        f"/v1/agreements/terms/{term['id']}",
        json={"text": f"Probe term {uuid.uuid4().hex[:8]}"},
        headers=context.headers,
    )


def _probe_remove_term(context: ProbeContext) -> Any:
    added = _probe_add_term(context)
    assert added.status_code == 200, added.text
    (term,) = added.json()["terms"]
    return context.server.post(
        f"/v1/agreements/terms/{term['id']}/remove", json={}, headers=context.headers
    )


def _probe_confirm(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/agreements/{_probe_shared(context)['id']}/confirm",
        json={},
        headers=context.headers,
    )


QUERY_PROBES = {
    "AgreementManager.mine_route": _probe_mine,
    "AgreementManager.remove_route": _probe_remove,
    "AgreementManager.remove_party_route": _probe_remove_party,
    "AgreementManager.start_route": _probe_start,
    "AgreementManager.change_route": _probe_change,
    "AgreementManager.add_party_route": _probe_add_party,
    "AgreementManager.add_term_route": _probe_add_term,
    "AgreementManager.change_term_route": _probe_change_term,
    "AgreementManager.remove_term_route": _probe_remove_term,
    "AgreementManager.confirm_route": _probe_confirm,
}


class TestAgreementsQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Agreements

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Starting, changing and confirming one agreement do the same work
        however many other agreements, parties and terms there are."""
        prober, mate, bystander = (create_user(server) for _ in range(3))
        team = create_team(server, prober.id, name=f"Probe {uuid.uuid4().hex}")
        for member in (mate, bystander):
            add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "AgreementManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=prober,
                team=team,
                entity=None,
                headers={"Authorization": f"Bearer {prober.jwt}"},
                extra={"mate": mate, "bystander": bystander},
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "agreements"),
        )

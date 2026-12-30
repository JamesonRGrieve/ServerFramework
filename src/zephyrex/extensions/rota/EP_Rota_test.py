# SPDX-License-Identifier: AGPL-3.0-or-later
"""The rota against a real server: the owner sets the nights; members see the
rota and its schedule and strangers do not; a swap needs both people, and
moves the night only once the other one accepts."""

import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.rota.BLL_Rota import scheduled
from zephyrex.extensions.rota.EXT_Rota import EXT_Rota
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import (
    add_user_to_team,
    create_team,
    create_user,
    current_if_match,
)
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

MONDAY = date(2026, 6, 1)


class Night:
    def __init__(self, day_index: int, user_id: str) -> None:
        self.day_index, self.user_id = day_index, user_id


class Swap:
    def __init__(self, night: date, frm: str, to: str, status: str) -> None:
        self.night, self.from_user_id, self.to_user_id, self.status = (
            night,
            frm,
            to,
            status,
        )
        self.created_at = self.updated_at = None


def test_the_schedule_repeats_and_applies_accepted_swaps():
    nights = [Night(0, "a"), Night(1, "b")]
    swaps = [
        Swap(MONDAY + timedelta(days=2), "a", "b", "accepted"),
        Swap(MONDAY + timedelta(days=3), "b", "a", "pending"),
    ]
    found = scheduled(MONDAY, 2, nights, swaps, MONDAY - timedelta(days=1), 5)
    assert [(n.night.isoformat(), n.user_id, n.swapped) for n in found] == [
        ("2026-05-31", None, False),
        ("2026-06-01", "a", False),
        ("2026-06-02", "b", False),
        ("2026-06-03", "b", True),
        ("2026-06-04", "b", False),
    ]


class TestRota(ExtensionServerMixin):
    extension_class = EXT_Rota

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @pytest.fixture(scope="class")
    def household(self, server) -> Dict[str, Any]:
        owner, alex, sam, stranger = (create_user(server) for _ in range(4))
        # The household shares a team, so the owner can hand nights to them;
        # the stranger is in none of theirs.
        team = create_team(server, owner.id, name=f"Household {uuid.uuid4().hex[:8]}")
        for member in (alex, sam):
            add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        rota = server.post(
            "/v1/rota",
            json={
                "rota": {
                    "name": "Nights",
                    "cycle_days": 2,
                    "starts_on": MONDAY.isoformat(),
                }
            },
            headers=self._headers(owner),
        )
        assert rota.status_code == 201, rota.text
        rota_id = rota.json()["rota"]["id"]
        for index, who in ((0, alex), (1, sam)):
            night = server.post(
                "/v1/rota_night",
                json={
                    "rota_night": {
                        "rota_id": rota_id,
                        "day_index": index,
                        "user_id": who.id,
                    }
                },
                headers=self._headers(owner),
            )
            assert night.status_code == 201, night.text
        return {
            "owner": owner,
            "alex": alex,
            "sam": sam,
            "stranger": stranger,
            "rota_id": rota_id,
        }

    def test_only_the_owner_sets_nights(self, server, household):
        response = server.post(
            "/v1/rota_night",
            json={
                "rota_night": {
                    "rota_id": household["rota_id"],
                    "day_index": 0,
                    "user_id": household["sam"].id,
                }
            },
            headers=self._headers(household["alex"]),
        )
        assert response.status_code == 404, response.text
        twice = server.post(
            "/v1/rota_night",
            json={
                "rota_night": {
                    "rota_id": household["rota_id"],
                    "day_index": 0,
                    "user_id": household["sam"].id,
                }
            },
            headers=self._headers(household["owner"]),
        )
        assert twice.status_code == 409, twice.text

    def test_a_night_goes_only_to_someone_the_owner_can_see(self, server):
        owner, mate, stranger = (create_user(server) for _ in range(3))
        team = create_team(server, owner.id, name=f"Rota {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, mate.id, team.id, env("USER_ROLE_ID"))
        headers = self._headers(owner)
        rota = server.post(
            "/v1/rota",
            json={
                "rota": {
                    "name": "Solo",
                    "cycle_days": 2,
                    "starts_on": MONDAY.isoformat(),
                }
            },
            headers=headers,
        )
        assert rota.status_code == 201, rota.text
        rota_id = rota.json()["rota"]["id"]

        def night(day_index: int, user_id: str) -> Any:
            return server.post(
                "/v1/rota_night",
                json={
                    "rota_night": {
                        "rota_id": rota_id,
                        "day_index": day_index,
                        "user_id": user_id,
                    }
                },
                headers=headers,
            )

        for unseen in (stranger.id, str(uuid.uuid4())):
            assert night(0, unseen).status_code == 404
        # The stranger was not made a member: they still cannot read it.
        refused = server.get(
            f"/v1/rotas/{rota_id}/schedule", headers=self._headers(stranger)
        )
        assert refused.status_code == 404
        made = night(0, mate.id)
        assert made.status_code == 201, made.text
        url = f"/v1/rota_night/{made.json()['rota_night']['id']}"
        for unseen in (stranger.id, str(uuid.uuid4())):
            moved = server.put(
                url,
                json={"rota_night": {"user_id": unseen}},
                headers={**headers, **current_if_match(server, url, headers)},
            )
            assert moved.status_code == 404, moved.text
        kept = server.get(url, headers=headers).json()["rota_night"]
        assert kept["user_id"] == mate.id
        assert (
            server.get(
                f"/v1/rotas/{rota_id}/schedule", headers=self._headers(stranger)
            ).status_code
            == 404
        )

    def test_mine_reads_nights_once_however_many_rotas(self, server) -> None:
        """/mine reads every rota's nights in one read, not one per rota, and
        each rota still shows its own nights."""
        import re

        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        from zephyrex.extensions.rota.BLL_Rota import RotaNightModel

        base = server.app.state.model_registry.DB.manager.Base
        table = RotaNightModel.DB(base).__tablename__
        pattern = re.compile(rf"\bfrom\s+\"?{table}\"?\b")
        owner, mate = create_user(server), create_user(server)
        team = create_team(server, owner.id, name=f"Mine {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, mate.id, team.id, env("USER_ROLE_ID"))

        def add(n: int) -> None:
            for _ in range(n):
                name = f"R{uuid.uuid4().hex[:6]}"
                rota = server.post(
                    "/v1/rota",
                    json={
                        "rota": {
                            "name": name,
                            "cycle_days": 3,
                            "starts_on": MONDAY.isoformat(),
                        }
                    },
                    headers=self._headers(owner),
                )
                assert rota.status_code == 201, rota.text
                rota_id = rota.json()["rota"]["id"]
                for index, who in ((0, owner), (2, mate)):
                    night = server.post(
                        "/v1/rota_night",
                        json={
                            "rota_night": {
                                "rota_id": rota_id,
                                "day_index": index,
                                "user_id": who.id,
                            }
                        },
                        headers=self._headers(owner),
                    )
                    assert night.status_code == 201, night.text

        def reads(user: Any) -> int:
            seen = [0]

            def before(conn, cursor, statement, parameters, context, many):
                lowered = statement.lower().strip()
                if lowered.startswith("select") and pattern.search(lowered):
                    seen[0] += 1

            event.listen(Engine, "before_cursor_execute", before)
            try:
                mine = server.get("/v1/rotas/mine", headers=self._headers(user))
            finally:
                event.remove(Engine, "before_cursor_execute", before)
            assert mine.status_code == 200, mine.text
            for entry in mine.json()["rotas"]:
                assert [(n["day_index"], n["user_id"]) for n in entry["nights"]] == [
                    (0, str(owner.id)),
                    (2, str(mate.id)),
                ]
            return seen[0]

        add(1)
        one = reads(owner)
        add(5)
        assert reads(owner) == one >= 1
        # A member (not the keeper) sees the same rotas, read the same way.
        assert reads(mate) == one

    def test_members_see_the_rota_and_strangers_do_not(self, server, household):
        mine = server.get(
            "/v1/rotas/mine", headers=self._headers(household["alex"])
        ).json()["rotas"]
        assert [rota["name"] for rota in mine] == ["Nights"]
        theirs = server.get(
            "/v1/rotas/mine", headers=self._headers(household["stranger"])
        ).json()["rotas"]
        assert theirs == []
        refused = server.get(
            f"/v1/rotas/{household['rota_id']}/schedule",
            headers=self._headers(household["stranger"]),
        )
        assert refused.status_code == 404

    def test_a_swap_needs_the_other_person(self, server, household):
        rota_id, alex, sam = household["rota_id"], household["alex"], household["sam"]
        night = (MONDAY + timedelta(days=4)).isoformat()  # an Alex night
        asked = server.post(
            f"/v1/rotas/{rota_id}/swaps",
            json={"night": night, "to_user_id": sam.id},
            headers=self._headers(alex),
        )
        assert asked.status_code == 200, asked.text
        swap = asked.json()
        assert swap["status"] == "pending"

        def with_whom() -> str:
            schedule = server.get(
                f"/v1/rotas/{rota_id}/schedule",
                params={"start": night, "days": 1},
                headers=self._headers(alex),
            ).json()
            return str(schedule["nights"][0]["user_id"])

        assert with_whom() == alex.id
        refused = server.post(
            f"/v1/rotas/swaps/{swap['id']}/answer",
            json={"accept": True},
            headers=self._headers(alex),
        )
        assert refused.status_code == 403, refused.text
        outsider = server.post(
            f"/v1/rotas/swaps/{swap['id']}/answer",
            json={"accept": True},
            headers=self._headers(household["owner"]),
        )
        assert outsider.status_code == 404, outsider.text
        accepted = server.post(
            f"/v1/rotas/swaps/{swap['id']}/answer",
            json={"accept": True},
            headers=self._headers(sam),
        )
        assert accepted.status_code == 200, accepted.text
        assert with_whom() == sam.id

    def test_only_the_two_people_can_ask(self, server, household):
        night = (MONDAY + timedelta(days=6)).isoformat()  # an Alex night
        response = server.post(
            f"/v1/rotas/{household['rota_id']}/swaps",
            json={"night": night, "to_user_id": household["alex"].id},
            headers=self._headers(household["sam"]),
        )
        assert (
            response.status_code == 422
        ), response.text  # handed to whoever has it already

    def test_erasing_an_account_takes_its_rotas_and_leaves_its_nights_open(
        self, server, household
    ):
        from zephyrex.extensions.rota.BLL_Rota import erase_rota

        registry = server.app.state.model_registry
        erase_rota(household["sam"].id, registry)
        erase_rota(household["sam"].id, registry)
        mine = server.get(
            "/v1/rotas/mine", headers=self._headers(household["owner"])
        ).json()["rotas"]
        assert [night["user_id"] for night in mine[0]["nights"]] == [
            household["alex"].id
        ]
        # Each night carries its id and version, for the owner to change it.
        assert all(night["id"] and night["created_at"] for night in mine[0]["nights"])
        erase_rota(household["owner"].id, registry)
        assert (
            server.get(
                "/v1/rotas/mine", headers=self._headers(household["alex"])
            ).json()["rotas"]
            == []
        )


def test_swaps_of_a_swapped_night_follow_on_in_order():
    """A night handed from a to b, then from b to c, is c's; a later swap
    from someone who no longer holds it moves nothing."""
    nights = [Night(0, "a")]
    night = MONDAY + timedelta(days=1)
    first, second, stale = (
        Swap(night, "a", "b", "accepted"),
        Swap(night, "b", "c", "accepted"),
        Swap(night, "a", "d", "accepted"),
    )
    for order, swap in enumerate((first, second, stale)):
        swap.updated_at = datetime(2026, 6, 1, 12, order)
    (found,) = scheduled(MONDAY, 1, nights, [stale, second, first], night, 1)
    assert (found.user_id, found.swapped) == ("c", True)


class TestSwapAnswersRecheckTheHolder(ExtensionServerMixin):
    """Accepting a swap hands over a night only while its asker still holds
    it: not after the owner reassigned it, nor after another swap moved it."""

    extension_class = EXT_Rota
    NIGHT = MONDAY + timedelta(days=3)  # day 0 of a 3-night cycle: Alex's

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @pytest.fixture
    def rota(self, server) -> Dict[str, Any]:
        owner, alex, sam, kim = (create_user(server) for _ in range(4))
        team = create_team(server, owner.id, name=f"Household {uuid.uuid4().hex[:8]}")
        for member in (alex, sam, kim):
            add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        made = server.post(
            "/v1/rota",
            json={
                "rota": {"name": "Nights", "cycle_days": 3, "starts_on": str(MONDAY)}
            },
            headers=self._headers(owner),
        )
        assert made.status_code == 201, made.text
        rota_id = made.json()["rota"]["id"]
        night_ids = []
        for index, who in enumerate((alex, sam, kim)):
            night = server.post(
                "/v1/rota_night",
                json={
                    "rota_night": {
                        "rota_id": rota_id,
                        "day_index": index,
                        "user_id": who.id,
                    }
                },
                headers=self._headers(owner),
            )
            assert night.status_code == 201, night.text
            night_ids.append(night.json()["rota_night"]["id"])
        return {
            "owner": owner,
            "alex": alex,
            "sam": sam,
            "kim": kim,
            "rota_id": rota_id,
            "night_ids": night_ids,
        }

    def _ask(self, server, rota, asker, to) -> Dict[str, Any]:
        asked = server.post(
            f"/v1/rotas/{rota['rota_id']}/swaps",
            json={"night": str(self.NIGHT), "to_user_id": to.id},
            headers=self._headers(asker),
        )
        assert asked.status_code == 200, asked.text
        swap: Dict[str, Any] = asked.json()
        return swap

    def _answer(self, server, swap, who) -> Any:
        return server.post(
            f"/v1/rotas/swaps/{swap['id']}/answer",
            json={"accept": True},
            headers=self._headers(who),
        )

    def _holder(self, server, rota) -> str:
        schedule = server.get(
            f"/v1/rotas/{rota['rota_id']}/schedule",
            params={"start": str(self.NIGHT), "days": 1},
            headers=self._headers(rota["owner"]),
        ).json()
        return str(schedule["nights"][0]["user_id"])

    def _status(self, server, rota, swap) -> str:
        swaps = server.get(
            f"/v1/rotas/{rota['rota_id']}/swaps", headers=self._headers(rota["owner"])
        ).json()["swaps"]
        return str(next(s for s in swaps if s["id"] == swap["id"])["status"])

    def test_a_night_the_owner_reassigned_is_not_handed_over(self, server, rota):
        swap = self._ask(server, rota, rota["alex"], rota["sam"])
        url = f"/v1/rota_night/{rota['night_ids'][0]}"
        headers = self._headers(rota["owner"])
        moved = server.put(
            url,
            json={"rota_night": {"user_id": rota["kim"].id}},
            headers={**headers, **current_if_match(server, url, headers)},
        )
        assert moved.status_code == 200, moved.text
        refused = self._answer(server, swap, rota["sam"])
        assert refused.status_code == 409, refused.text
        assert self._status(server, rota, swap) == "pending"
        assert self._holder(server, rota) == rota["kim"].id

    def test_a_night_already_handed_over_is_not_handed_over_again(self, server, rota):
        to_sam = self._ask(server, rota, rota["alex"], rota["sam"])
        to_kim = self._ask(server, rota, rota["alex"], rota["kim"])
        assert self._answer(server, to_sam, rota["sam"]).status_code == 200
        refused = self._answer(server, to_kim, rota["kim"])
        assert refused.status_code == 409, refused.text
        assert self._status(server, rota, to_kim) == "pending"
        assert self._holder(server, rota) == rota["sam"].id

    def test_a_night_handed_over_can_be_handed_on(self, server, rota):
        to_sam = self._ask(server, rota, rota["alex"], rota["sam"])
        assert self._answer(server, to_sam, rota["sam"]).status_code == 200
        to_kim = self._ask(server, rota, rota["sam"], rota["kim"])
        assert self._answer(server, to_kim, rota["kim"]).status_code == 200
        assert self._holder(server, rota) == rota["kim"].id

    def test_two_accepts_at_once_hand_the_night_over_once(self, server, rota):
        """Two people accepting swaps of the same night at the same moment:
        one wins, the other is refused, never both."""
        import threading

        from fastapi import HTTPException

        from zephyrex.extensions.rota.BLL_Rota import RotaSwapManager, SwapAnswer

        registry = server.app.state.model_registry
        to_sam = self._ask(server, rota, rota["alex"], rota["sam"])
        to_kim = self._ask(server, rota, rota["alex"], rota["kim"])
        start = threading.Barrier(2)
        outcomes: Dict[str, Any] = {}

        def accept(name: str, swap: Dict[str, Any], who: Any) -> None:
            manager = RotaSwapManager(requester_id=who.id, model_registry=registry)
            start.wait()
            try:
                manager.answer_route(swap["id"], SwapAnswer(accept=True))
                outcomes[name] = 200
            except HTTPException as refused:
                outcomes[name] = refused.status_code

        threads = [
            threading.Thread(target=accept, args=("sam", to_sam, rota["sam"])),
            threading.Thread(target=accept, args=("kim", to_kim, rota["kim"])),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert sorted(outcomes.values()) == [200, 409], outcomes
        winner = next(name for name, code in outcomes.items() if code == 200)
        assert self._holder(server, rota) == rota[winner].id


def test_a_swap_read_with_its_night_as_a_datetime_still_applies():
    """A row read straight from the table may hold the night as midnight's
    datetime: it is the same night."""
    night = MONDAY + timedelta(days=1)
    swap = Swap(datetime(night.year, night.month, night.day), "a", "b", "accepted")
    (found,) = scheduled(MONDAY, 1, [Night(0, "a")], [swap], night, 1)
    assert (found.user_id, found.swapped) == ("b", True)


@pytest.mark.parametrize("stored", ["2026-06-02", "2026-06-02 00:00:00.000000"])
def test_a_swap_read_with_its_night_as_text_still_applies(stored):
    """The builder keeps a date as its ISO text: read straight from the
    table, the night is a string, and it is the same night."""
    night = MONDAY + timedelta(days=1)
    swap = Swap(night, "a", "b", "accepted")
    setattr(swap, "night", stored)
    (found,) = scheduled(MONDAY, 1, [Night(0, "a")], [swap], night, 1)
    assert (found.user_id, found.swapped) == ("b", True)


# Query probes (zephyrex.testing.QueryProbes), on a two-night rota of the
# prober's: day 0 is the prober's, day 1 their mate's. Each ask takes a new
# prober night, so asks never collide. The world's copies are the prober's own
# rotas, so mine_route, which lists every rota one is in, is asked by someone
# in none.
def _probe_night(context: ProbeContext) -> str:
    context.extra["nights"] = context.extra.get("nights", 0) + 1
    return (MONDAY + timedelta(days=2 * context.extra["nights"])).isoformat()


def _probe_ask(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/rotas/{context.extra['rota_id']}/swaps",
        json={"night": _probe_night(context), "to_user_id": context.extra["mate"].id},
        headers=context.headers,
    )


def _probe_answer(context: ProbeContext) -> Any:
    asked = _probe_ask(context)
    assert asked.status_code == 200, asked.text
    mate = context.extra["mate"]
    return context.server.post(
        f"/v1/rotas/swaps/{asked.json()['id']}/answer",
        json={"accept": True},
        headers={"Authorization": f"Bearer {mate.jwt}"},
    )


def _probe_schedule(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/rotas/{context.extra['rota_id']}/schedule",
        params={"start": MONDAY.isoformat(), "days": 14},
        headers=context.headers,
    )


def _probe_mine(context: ProbeContext) -> Any:
    bystander = context.extra["bystander"]
    return context.server.get(
        "/v1/rotas/mine", headers={"Authorization": f"Bearer {bystander.jwt}"}
    )


def _probe_swaps(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/rotas/{context.extra['rota_id']}/swaps", headers=context.headers
    )


QUERY_PROBES = {
    "RotaSwapManager.mine_route": _probe_mine,
    "RotaSwapManager.ask_route": _probe_ask,
    "RotaSwapManager.answer_route": _probe_answer,
    "RotaSwapManager.schedule_route": _probe_schedule,
    "RotaSwapManager.swaps_route": _probe_swaps,
}


class TestRotaQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Rota

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Asking, answering and reading one rota's swaps and schedule do the
        same work however many other rotas, nights and swaps there are."""
        prober, mate = create_user(server), create_user(server)
        team = create_team(server, prober.id, name=f"Probe {uuid.uuid4().hex}")
        add_user_to_team(server, mate.id, team.id, env("USER_ROLE_ID"))
        headers = {"Authorization": f"Bearer {prober.jwt}"}
        rota = server.post(
            "/v1/rota",
            json={
                "rota": {
                    "name": "Probe nights",
                    "cycle_days": 2,
                    "starts_on": MONDAY.isoformat(),
                }
            },
            headers=headers,
        )
        assert rota.status_code == 201, rota.text
        rota_id = rota.json()["rota"]["id"]
        for index, who in ((0, prober), (1, mate)):
            night = server.post(
                "/v1/rota_night",
                json={
                    "rota_night": {
                        "rota_id": rota_id,
                        "day_index": index,
                        "user_id": who.id,
                    }
                },
                headers=headers,
            )
            assert night.status_code == 201, night.text
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "RotaSwapManager"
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
                headers=headers,
                extra={
                    "rota_id": rota_id,
                    "mate": mate,
                    "bystander": create_user(server),
                },
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "rota"),
        )

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A signed-in account answers an invitation by its code alone:
POST /v1/user/invitation/answer with ``{invitation_code, action}``.

The emailed link carries the code and the address, not the invitation's id
(``/join?code=&email=``). The per-id answer (PATCH /v1/invitation/{id})
needs the id, and an invitation sent to an address is not listed for an
account whose email is unverified, so a returning user invited by email had
no way to accept: only registering with ``invitation_code`` worked.

Accepting goes through the same path as the per-id answer (the same use
counter, the same membership grant) and leaves an invitee row bound to the
caller. A code that is unknown, expired, used up or revoked is a 404 with
one body, so the answer says nothing about which. A member of the team is
answered 409. Declining marks the caller's own pending row; with none it is
a 404. A code is a bearer secret: guesses are limited as sign-ins are, per
address and per account. It is an action, not a versioned row update, so it
needs no If-Match, and no PATCH variant exists."""

import uuid
from typing import Any, Dict, Iterator

import pytest
from fastapi.routing import iter_route_contexts

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationManager,
    InviteeManager,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib import InboundSecurity
from zephyrex.lib.Environment import env
from zephyrex.lib.Preconditions import IF_MATCH_REQUIRED_SETTING
from zephyrex.logic.BLL_Auth import UserManager, UserTeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user

ANSWER = "/v1/user/invitation/answer"
NOT_FOUND = {"detail": "Invitation not found"}


@pytest.fixture(autouse=True)
def fresh_rate_limits() -> Iterator[None]:
    """Every request here comes from the test client's one address; each
    test counts its own attempts."""
    before = InboundSecurity._rate_limit_counter
    InboundSecurity.set_rate_limit_counter(InboundSecurity._InMemoryCounter())
    yield
    InboundSecurity.set_rate_limit_counter(before)


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _answer(server: Any, user: Any, code: str, action: str = "accept") -> Any:
    return server.post(
        ANSWER,
        json={"invitation_code": code, "action": action},
        headers=_bearer(user),
    )


def _root_invitations(model_registry: Any) -> InvitationManager:
    return InvitationManager(requester_id=env("ROOT_ID"), model_registry=model_registry)


def _memberships(model_registry: Any, user_id: str, team_id: str) -> Any:
    return UserTeamManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(user_id=user_id, team_id=team_id)


def _rows(model_registry: Any, invitation_id: str) -> Any:
    return InviteeManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(invitation_id=invitation_id)


class TestAnswerByCode(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _emailed(self, server: Any, model_registry: Any, max_uses: int = 5) -> Any:
        """A returning user, invited to a team by their address: the email
        carries the code and the address, nothing else."""
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"ans {uuid.uuid4().hex[:8]}")
        returning = create_user(server)
        invitations = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        )
        invitation = invitations.create(
            team_id=team.id, role_id=env("USER_ROLE_ID"), max_uses=max_uses
        )
        invitations.add_invitee(invitation.id, email=returning.email)
        code = str(_root_invitations(model_registry).get(id=invitation.id).code)
        return owner, team, invitation, returning, code

    def test_a_returning_user_accepts_by_the_code_from_the_link(
        self, server, model_registry
    ):
        _, team, invitation, returning, code = self._emailed(server, model_registry)

        answer = _answer(server, returning, code)

        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert body["invitation"]["id"] == str(invitation.id)
        assert body["team"] == {"id": str(team.id), "name": team.name}
        assert body["role"]["id"] == env("USER_ROLE_ID")
        assert "code" not in body["invitation"]
        assert [
            str(m.role_id) for m in _memberships(model_registry, returning.id, team.id)
        ] == [env("USER_ROLE_ID")]
        bound = [
            r
            for r in _rows(model_registry, invitation.id)
            if str(r.user_id or "") == str(returning.id)
        ]
        assert len(bound) == 1
        assert bound[0].accepted_at is not None and bound[0].took_use
        uses = _root_invitations(model_registry).get(id=invitation.id).uses
        assert uses == 1

    def test_the_answer_needs_no_if_match(self, server, model_registry, monkeypatch):
        monkeypatch.setenv(IF_MATCH_REQUIRED_SETTING, "true")
        _, _, _, returning, code = self._emailed(server, model_registry)

        answer = _answer(server, returning, code)

        assert answer.status_code == 200, answer.text

    def test_it_is_a_post_and_never_a_patch(self, server):
        methods = set()
        for context in iter_route_contexts(server.app.routes):
            path = context.path or str(getattr(context.route, "path", ""))
            if path == ANSWER:
                methods |= set(getattr(context.route, "methods", None) or ())
        assert methods == {"POST"}
        # The list of the caller's invitations is still there, read-only.
        paths = {
            context.path or str(getattr(context.route, "path", ""))
            for context in iter_route_contexts(server.app.routes)
        }
        assert "/v1/user/invitation" in paths

    def test_a_replayed_code_after_its_last_use_is_not_found(
        self, server, model_registry
    ):
        _, _, invitation, returning, code = self._emailed(
            server, model_registry, max_uses=1
        )
        assert _answer(server, returning, code).status_code == 200
        latecomer = create_user(server)

        replayed = _answer(server, latecomer, code)
        wrong = _answer(server, latecomer, f"nope{uuid.uuid4().hex[:8]}")

        assert replayed.status_code == 404, replayed.text
        assert replayed.json() == wrong.json()
        assert _root_invitations(model_registry).get(id=invitation.id).uses == 1

    def test_a_wrong_code_is_not_found(self, server, model_registry):
        stranger = create_user(server)

        answer = _answer(server, stranger, f"nope{uuid.uuid4().hex[:8]}")

        assert answer.status_code == 404, answer.text
        assert answer.json() == NOT_FOUND

    def test_a_revoked_invitations_code_is_not_found_like_a_wrong_one(
        self, server, model_registry
    ):
        owner, _, invitation, returning, code = self._emailed(server, model_registry)
        InvitationManager(requester_id=owner.id, model_registry=model_registry).delete(
            id=invitation.id
        )

        revoked = _answer(server, returning, code)
        wrong = _answer(server, returning, f"nope{uuid.uuid4().hex[:8]}")

        assert revoked.status_code == 404, revoked.text
        assert revoked.json() == wrong.json()

    def test_a_member_of_the_team_is_answered_409(self, server, model_registry):
        _, team, invitation, returning, code = self._emailed(server, model_registry)
        add_user_to_team(server, returning.id, team.id, env("USER_ROLE_ID"))

        answer = _answer(server, returning, code)

        assert answer.status_code == 409, answer.text
        assert _root_invitations(model_registry).get(id=invitation.id).uses == 0

    def test_declining_marks_the_callers_own_row(self, server, model_registry):
        owner = create_user(server)
        invited = create_user(server)
        team = create_team(server, owner.id, name=f"dec {uuid.uuid4().hex[:8]}")
        shared = create_team(server, owner.id, name=f"sh {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, invited.id, shared.id, env("USER_ROLE_ID"))
        invitation = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("USER_ROLE_ID"), user_id=invited.id)
        code = str(_root_invitations(model_registry).get(id=invitation.id).code)

        answer = _answer(server, invited, code, action="decline")

        assert answer.status_code == 200, answer.text
        assert answer.json()["team"]["id"] == str(team.id)
        mine = [
            r
            for r in _rows(model_registry, invitation.id)
            if str(r.user_id or "") == str(invited.id)
        ]
        assert len(mine) == 1 and mine[0].declined_at is not None
        assert _memberships(model_registry, invited.id, team.id) == []

    def test_declining_with_no_row_of_ones_own_is_not_found(
        self, server, model_registry
    ):
        _, _, invitation, returning, code = self._emailed(server, model_registry)

        answer = _answer(server, returning, code, action="decline")

        assert answer.status_code == 404, answer.text
        assert answer.json() == NOT_FOUND
        # The address's row is not the account's to answer.
        rows = _rows(model_registry, invitation.id)
        assert all(r.declined_at is None for r in rows)

    def test_guessing_codes_trips_the_limit(self, server, model_registry):
        guesser = create_user(server)

        answers = [
            _answer(server, guesser, f"nope{uuid.uuid4().hex[:8]}").status_code
            for _ in range(11)
        ]

        assert answers[:10] == [404] * 10
        assert answers[10] == 429

    def test_the_limit_is_per_account_across_addresses(self, server, model_registry):
        guesser = create_user(server)

        def guess(address: str) -> int:
            try:
                UserManager.answer_invitation_by_code(
                    body={
                        "invitation_code": f"nope{uuid.uuid4().hex[:8]}",
                        "action": "accept",
                    },
                    ip_address=address,
                    authorization=f"Bearer {guesser.jwt}",
                    model_registry=model_registry,
                )
            except Exception as refused:  # noqa: BLE001 - the status is checked
                return int(getattr(refused, "status_code", 0))
            return 200

        answers = [guess(f"203.0.113.{n}") for n in range(11)]

        assert answers[:10] == [404] * 10
        assert answers[10] == 429

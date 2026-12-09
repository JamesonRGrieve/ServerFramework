# SPDX-License-Identifier: AGPL-3.0-or-later
"""Endpoint tests for the auth_api_keys extension.

Runs against a real app with ``auth_api_keys`` loaded (``ExtensionServerMixin``).
The CRUD surface (GET/LIST/SEARCH/DELETE) and issued-key authentication are
exercised over HTTP. The issue/validate/rotate flows are exercised through a
real ``APIKeyManager`` bound to the same app registry and database, because
the framework's ``@custom_route`` REST adapter (``lib/CustomRoute.py``) cannot
yet dispatch these routes: it inspects the hook-wrapped method's
``(self, *args, **kwargs)`` signature and so never passes ``body``, it does
not await ``async`` route methods, and it resolves the manager with the
manager's JWT auth even for ``authentication_type="none"`` routes.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import (
    LAST_USED_RESOLUTION,
    APIKeyIssueResponse,
    APIKeyManager,
    APIKeyModel,
)
from zephyrex.extensions.auth_api_keys.EXT_Auth_APIKeys import EXT_Auth_APIKeys
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager, resolve_api_key_principal_slot
from zephyrex.testing.factories import current_if_match

API_KEYS = "/v1/auth/api-keys"
# The envelope key is the model's wire name, acronyms kept whole.
SEARCH_BODY_KEY = "api_key"


def _bearer(credential: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


def _assert_no_secret(payload: Any, raw: Optional[str] = None) -> None:
    """Walk a response body: no ``key_hash``/``key`` field, no raw key value."""
    if isinstance(payload, dict):
        assert "key_hash" not in payload, payload
        assert "key" not in payload, payload
        for value in payload.values():
            _assert_no_secret(value, raw)
    elif isinstance(payload, list):
        for value in payload:
            _assert_no_secret(value, raw)
    elif raw is not None:
        assert payload != raw


@pytest.mark.ep
@pytest.mark.auth
class TestAPIKeyEndpoints(ExtensionServerMixin):
    extension_class = EXT_Auth_APIKeys

    @staticmethod
    def _manager(model_registry: Any, requester_id: str) -> APIKeyManager:
        return APIKeyManager(requester_id=requester_id, model_registry=model_registry)

    def _issue(
        self, model_registry: Any, requester_id: str, **fields: Any
    ) -> APIKeyIssueResponse:
        fields.setdefault("name", "test key")
        return self._manager(model_registry, requester_id).issue_key(**fields)

    def _is_valid(self, model_registry: Any, raw: str) -> bool:
        return (
            self._manager(model_registry, env("ROOT_ID")).validate_key(raw) is not None
        )

    # -- issuance & write-only secrets -------------------------------------

    def test_issue_returns_raw_key_once(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id, name="issue-once")
        assert issued.key
        assert issued.name == "issue-once"
        assert "key_hash" not in issued.model_dump()

        fetched = server.get(f"{API_KEYS}/{issued.id}", headers=_bearer(admin_a.jwt))
        assert fetched.status_code == 200, fetched.text
        assert issued.id in fetched.text
        assert issued.key not in fetched.text
        _assert_no_secret(fetched.json(), issued.key)

    def test_list_and_search_never_expose_key_or_hash(
        self, server, model_registry, admin_a
    ):
        issued = self._issue(model_registry, admin_a.id, name="list-hidden")

        listed = server.get(API_KEYS, headers=_bearer(admin_a.jwt))
        assert listed.status_code == 200, listed.text
        assert issued.id in listed.text
        assert issued.key not in listed.text
        _assert_no_secret(listed.json(), issued.key)

        searched = server.post(
            f"{API_KEYS}/search",
            json={SEARCH_BODY_KEY: {"name": {"eq": "list-hidden"}}},
            headers=_bearer(admin_a.jwt),
        )
        assert searched.status_code == 200, searched.text
        assert issued.id in searched.text
        assert issued.key not in searched.text
        _assert_no_secret(searched.json(), issued.key)

    # -- validation --------------------------------------------------------

    def test_validate_accepts_valid_key(self, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id)
        record = self._manager(model_registry, env("ROOT_ID")).validate_key(issued.key)
        assert record is not None
        assert record.id == issued.id
        assert record.user_id == admin_a.id
        assert record.role_id is None

    @staticmethod
    def _stamped_last_used(model_registry: Any, key_id: str) -> bool:
        KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
        row = KeyDB.get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=key_id,
            return_type="dto",
            override_dto=APIKeyModel,
        )
        return row is not None and row.last_used_at is not None

    def test_validate_stamps_last_used_at(self, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id)
        assert not self._stamped_last_used(model_registry, issued.id)
        assert self._is_valid(model_registry, issued.key)
        assert self._stamped_last_used(model_registry, issued.id)

    def test_issuing_a_key_needs_a_recent_sign_in(self, server, admin_a, set_env):
        """A key outlives the session that mints it: a session older than
        the step-up window is told to sign in again (401 step_up_required)."""
        body = {"name": f"step-up-{uuid.uuid4().hex[:6]}"}
        set_env("STEP_UP_MAX_AGE_SECONDS", "-1")
        refused = server.post(
            f"{API_KEYS}/issue", json=body, headers=_bearer(admin_a.jwt)
        )
        assert refused.status_code == 401, refused.text
        assert refused.json()["detail"]["code"] == "step_up_required"
        assert "insufficient_user_authentication" in refused.headers["www-authenticate"]
        set_env("STEP_UP_MAX_AGE_SECONDS", "86400")
        issued = server.post(
            f"{API_KEYS}/issue", json=body, headers=_bearer(admin_a.jwt)
        )
        assert issued.status_code in (200, 201), issued.text

    def test_an_api_key_cannot_reauthenticate(self, server, admin_a, model_registry):
        """Reauthentication renews a session; a key has none to renew."""
        issued = self._issue(model_registry, admin_a.id)
        refused = server.post(
            "/v1/user/reauthenticate",
            json={"password": "testpassword1"},
            headers=_bearer(issued.key),
        )
        assert refused.status_code == 400, refused.text
        assert "not an API key" in refused.text

    def test_a_browser_told_to_step_up_keeps_its_session(
        self, server, admin_a, set_env
    ):
        """The step-up 401 refuses one action, not the session: a request the
        session cookie authenticated gets no cookie-clearing Set-Cookie, while
        a 401 for a dead token still clears them."""
        from fastapi.testclient import TestClient

        from zephyrex.lib.SessionCookies import CSRF_COOKIE, SESSION_COOKIE

        browser = TestClient(server.app)
        cookie = f"{SESSION_COOKIE}={admin_a.jwt}; {CSRF_COOKIE}=csrf-token"
        set_env("STEP_UP_MAX_AGE_SECONDS", "-1")
        refused = browser.post(
            f"{API_KEYS}/issue",
            json={"name": f"step-up-{uuid.uuid4().hex[:6]}"},
            headers={"Cookie": cookie, "X-CSRF-Token": "csrf-token"},
        )
        assert refused.status_code == 401, refused.text
        assert refused.json()["detail"]["code"] == "step_up_required"
        assert refused.headers.get_list("set-cookie") == []

        dead = browser.get(
            "/v1/user",
            headers={"Cookie": f"{SESSION_COOKIE}=not-a-token; {CSRF_COOKIE}=x"},
        )
        assert dead.status_code == 401, dead.text
        cleared = dead.headers.get_list("set-cookie")
        assert any(c.startswith(f"{SESSION_COOKIE}=") for c in cleared)
        assert any(c.startswith(f"{CSRF_COOKIE}=") for c in cleared)

    def test_a_key_used_again_soon_is_not_stamped_again(
        self, model_registry, admin_a, monkeypatch
    ):
        """Every request a key authenticates was a write; the stamp is now
        refreshed only once LAST_USED_RESOLUTION has passed."""
        issued = self._issue(model_registry, admin_a.id)
        KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
        stamps = []
        real_touch = KeyDB.touch.__func__

        def counting_touch(cls: Any, *args: Any, **kwargs: Any) -> Any:
            if "last_used_at" in (kwargs.get("values") or {}):
                stamps.append(kwargs["id"])
            return real_touch(cls, *args, **kwargs)

        monkeypatch.setattr(KeyDB, "touch", classmethod(counting_touch))
        for _ in range(3):
            assert self._is_valid(model_registry, issued.key)
        assert stamps == [issued.id]

        # Once the stamp is older than the resolution, a use refreshes it.
        real_touch(
            KeyDB,
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=issued.id,
            values={
                "last_used_at": datetime.now(timezone.utc)
                - LAST_USED_RESOLUTION
                - timedelta(seconds=1)
            },
        )
        assert self._is_valid(model_registry, issued.key)
        assert stamps == [issued.id, issued.id]

    def test_a_use_does_not_make_an_earlier_read_stale(
        self, server, model_registry, admin_a
    ):
        """Using a key is not an edit to it: a page that read the key before
        it was used rotates it with the If-Match it read (ZC's false 412)."""
        issued = self._issue(model_registry, admin_a.id)
        headers = _bearer(admin_a.jwt)
        read = current_if_match(server, f"{API_KEYS}/{issued.id}", headers)
        assert self._is_valid(model_registry, issued.key)
        assert self._stamped_last_used(model_registry, issued.id)
        rotated = server.post(
            f"{API_KEYS}/rotate",
            json={"key_id": issued.id},
            headers={**headers, **read},
        )
        assert rotated.status_code in (200, 201), rotated.text

    def test_validate_rejects_unknown_key(self, model_registry):
        assert not self._is_valid(model_registry, "not-an-issued-key")

    def test_validate_rejects_revoked_key(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id)
        headers = _bearer(admin_a.jwt)
        revoked = server.delete(
            f"{API_KEYS}/{issued.id}",
            headers={
                **headers,
                **current_if_match(server, f"{API_KEYS}/{issued.id}", headers),
            },
        )
        assert revoked.status_code in (200, 204), revoked.text
        assert not self._is_valid(model_registry, issued.key)

    def test_validate_rejects_expired_key(self, model_registry, admin_a):
        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        issued = self._issue(model_registry, admin_a.id, expires_at=past)
        assert not self._is_valid(model_registry, issued.key)

    @staticmethod
    def _stamp(model_registry: Any, model: Any, row_id: str, **columns: Any) -> None:
        """Write ``columns`` straight to a row, as a direct DB write or a
        deletion by another path would leave it."""
        db = model.DB(model_registry.DB.manager.Base)
        with model_registry.DB.manager._get_db_session() as session:
            session.query(db).filter(db.id == row_id).update(
                {getattr(db, name): value for name, value in columns.items()},
                synchronize_session=False,
            )

    @pytest.mark.parametrize(
        "lapse", ["user_deleted", "user_disabled", "key_deleted", "team_deleted"]
    )
    def test_validate_rejects_a_key_whose_owner_no_longer_stands(
        self, server, model_registry, admin_a, lapse
    ):
        """``POST /validate`` is unauthenticated and answers relying
        services: it said valid, with the user, team and role, for the key
        of a deleted or disabled account, a soft-deleted key row, and a
        deleted team's key. Core's request auth re-checks the user; a
        relying service has only this answer."""
        import uuid

        from zephyrex.logic.BLL_Auth import TeamModel, UserModel
        from zephyrex.testing.factories import (
            add_user_to_team,
            create_team,
            create_user,
        )

        owner = create_user(server)
        team = create_team(server, admin_a.id, name=f"key {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, owner.id, team.id, env("ADMIN_ROLE_ID"))
        issued = self._issue(
            model_registry, owner.id, user_id=owner.id, team_id=team.id
        )
        assert self._is_valid(model_registry, issued.key)

        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        if lapse == "user_deleted":
            self._stamp(model_registry, UserModel, owner.id, deleted_at=past)
        elif lapse == "user_disabled":
            self._stamp(model_registry, UserModel, owner.id, active=False)
        elif lapse == "key_deleted":
            self._stamp(model_registry, APIKeyModel, issued.id, deleted_at=past)
        else:
            self._stamp(model_registry, TeamModel, team.id, deleted_at=past)
        assert not self._is_valid(model_registry, issued.key)

    def test_validate_rejects_a_deleted_teams_team_only_key(
        self, server, model_registry, admin_a
    ):
        """A key scoped to a team and no user speaks for nothing once the
        team is deleted."""
        import uuid

        from zephyrex.logic.BLL_Auth import TeamModel
        from zephyrex.testing.factories import create_team

        team = create_team(server, admin_a.id, name=f"solo {uuid.uuid4().hex[:8]}")
        issued = self._issue(model_registry, env("ROOT_ID"), team_id=team.id)
        record = self._manager(model_registry, env("ROOT_ID")).validate_key(issued.key)
        assert record is not None and record.user_id is None
        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        self._stamp(model_registry, TeamModel, team.id, deleted_at=past)
        assert not self._is_valid(model_registry, issued.key)

    def test_validate_route_answers_a_live_team_key_in_full_and_a_dead_one_bare(
        self, server, model_registry, admin_a
    ):
        """A live key on a live team answers valid with its ids; once its
        owner is deleted the answer is ``valid=false`` and names nobody."""
        import uuid

        from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import (
            APIKeyValidateRequest,
        )
        from zephyrex.logic.BLL_Auth import UserModel
        from zephyrex.testing.factories import (
            add_user_to_team,
            create_team,
            create_user,
        )

        owner = create_user(server)
        team = create_team(server, admin_a.id, name=f"live {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, owner.id, team.id, env("ADMIN_ROLE_ID"))
        issued = self._issue(
            model_registry, owner.id, user_id=owner.id, team_id=team.id
        )
        manager = self._manager(model_registry, env("ROOT_ID"))
        body = APIKeyValidateRequest(api_key=issued.key)

        live = manager.validate_route(body)
        assert live.valid is True
        assert (live.user_id, live.team_id) == (owner.id, team.id)

        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        self._stamp(model_registry, UserModel, owner.id, deleted_at=past)
        dead = manager.validate_route(body)
        assert dead.valid is False
        assert (dead.user_id, dead.team_id, dead.role_id) == (None, None, None)

    def test_erasing_an_account_revokes_its_keys_and_only_its_keys(
        self, server, model_registry, admin_a
    ):
        """The account-deletion handler revokes every key the account owns,
        leaves another account's alone, and is safe to run twice."""
        from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import (
            erase_api_keys,
        )
        from zephyrex.logic.BLL_Auth import account_deletion
        from zephyrex.testing.factories import create_user

        assert account_deletion._handlers.count(erase_api_keys) == 1
        owner, bystander = create_user(server), create_user(server)
        first = self._issue(model_registry, owner.id, name="one")
        second = self._issue(model_registry, owner.id, name="two")
        kept = self._issue(model_registry, bystander.id, name="kept")

        erase_api_keys(owner.id, model_registry)
        erase_api_keys(owner.id, model_registry)

        KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
        for issued, revoked in ((first, True), (second, True), (kept, False)):
            row = KeyDB.get(
                requester_id=env("ROOT_ID"),
                model_registry=model_registry,
                id=issued.id,
                return_type="dto",
                override_dto=APIKeyModel,
            )
            assert row.is_revoked is revoked, issued.name
        assert not self._is_valid(model_registry, first.key)
        assert self._is_valid(model_registry, kept.key)

    def test_an_account_deleted_by_root_has_its_keys_revoked(
        self, server, model_registry, admin_a
    ):
        """A server-side deletion (SCIM deprovisioning, admin tooling) goes
        through UserManager.delete and so the account-deletion event: the
        account's keys are revoked rows, not merely refused."""
        from zephyrex.testing.factories import create_user

        owner = create_user(server)
        issued = self._issue(model_registry, owner.id, name="doomed")
        assert self._is_valid(model_registry, issued.key)

        UserManager(requester_id=env("ROOT_ID"), model_registry=model_registry).delete(
            id=owner.id
        )

        row = APIKeyModel.DB(model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=issued.id,
            return_type="dto",
            override_dto=APIKeyModel,
        )
        assert row.is_revoked is True
        assert not self._is_valid(model_registry, issued.key)

    def test_validate_does_not_stamp_a_refused_key(
        self, server, model_registry, admin_a
    ):
        """A refused key is not a use: ``last_used_at`` stays unset."""
        from zephyrex.logic.BLL_Auth import UserModel
        from zephyrex.testing.factories import create_user

        owner = create_user(server)
        issued = self._issue(model_registry, owner.id)
        self._stamp(model_registry, UserModel, owner.id, active=False)
        assert not self._is_valid(model_registry, issued.key)
        assert not self._stamped_last_used(model_registry, issued.id)

    # -- rotation & revocation authorization -------------------------------

    def test_rotate_issues_working_key_and_retires_old(self, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id, name="to-rotate")
        rotated = self._manager(model_registry, admin_a.id).rotate_key(issued.id)
        assert rotated.key != issued.key
        assert rotated.id != issued.id
        assert rotated.name == "to-rotate"
        assert self._is_valid(model_registry, rotated.key)
        assert not self._is_valid(model_registry, issued.key)

    def test_a_rotation_whose_revoke_fails_leaves_no_second_key(
        self, model_registry, admin_a, monkeypatch
    ):
        """Minting the replacement and revoking the old key are one unit of
        work: a failed revoke leaves the old key alone and live."""
        name = "rotate-fails"
        issued = self._issue(model_registry, admin_a.id, name=name)

        def fail(self: Any, key_id: str) -> None:
            raise RuntimeError("revoke failed")

        monkeypatch.setattr(APIKeyManager, "revoke_key", fail)
        with pytest.raises(RuntimeError, match="revoke failed"):
            self._manager(model_registry, admin_a.id).rotate_key(issued.id)
        monkeypatch.undo()

        KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
        keys = KeyDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[KeyDB.user_id == admin_a.id, KeyDB.name == name],
        )
        assert [k["id"] for k in keys] == [issued.id]
        assert self._is_valid(model_registry, issued.key)

    def test_rotate_preserves_root_assigned_role(self, model_registry, admin_a):
        issued = self._issue(
            model_registry,
            env("ROOT_ID"),
            name="root-scoped",
            user_id=admin_a.id,
            role_id=env("USER_ROLE_ID"),
        )
        rotated = self._manager(model_registry, admin_a.id).rotate_key(issued.id)
        record = self._manager(model_registry, env("ROOT_ID")).validate_key(rotated.key)
        assert record is not None
        assert record.role_id == env("USER_ROLE_ID")

    def test_user_cannot_revoke_another_users_key(
        self, server, model_registry, admin_a, admin_b
    ):
        issued = self._issue(model_registry, admin_a.id)
        response = server.delete(
            f"{API_KEYS}/{issued.id}", headers=_bearer(admin_b.jwt)
        )
        assert response.status_code == 403, response.text
        with pytest.raises(HTTPException) as excinfo:
            self._manager(model_registry, admin_b.id).revoke_key(issued.id)
        assert excinfo.value.status_code == 403
        assert self._is_valid(model_registry, issued.key)

    def test_user_cannot_rotate_another_users_key(
        self, model_registry, admin_a, admin_b
    ):
        issued = self._issue(model_registry, admin_a.id)
        with pytest.raises(HTTPException) as excinfo:
            self._manager(model_registry, admin_b.id).rotate_key(issued.id)
        assert excinfo.value.status_code == 403
        assert self._is_valid(model_registry, issued.key)

    def test_user_cannot_issue_key_for_another_user(
        self, model_registry, admin_a, admin_b
    ):
        with pytest.raises(HTTPException) as excinfo:
            self._issue(model_registry, admin_a.id, user_id=admin_b.id)
        assert excinfo.value.status_code == 403

    def test_team_key_requires_membership(self, model_registry, admin_a, team_b):
        with pytest.raises(HTTPException) as excinfo:
            self._issue(model_registry, admin_a.id, team_id=team_b.id)
        assert excinfo.value.status_code == 403

    @pytest.mark.parametrize("lapse", ["expired", "team_deleted"])
    def test_team_key_requires_a_live_membership(
        self, server, model_registry, admin_a, lapse
    ):
        """#279: the membership gate passed an expired membership, and a
        membership of a deleted team, so a former member could mint a key
        scoped to a tenant they no longer belong to. A departed admin is
        refused like any former member."""
        import uuid

        from zephyrex.logic.BLL_Auth import TeamModel, UserTeamModel
        from zephyrex.testing.factories import (
            add_user_to_team,
            create_team,
            create_user,
        )

        member = create_user(server)
        team = create_team(server, admin_a.id, name=f"lapse {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, member.id, team.id, env("ADMIN_ROLE_ID"))
        issued = self._issue(model_registry, member.id, name="ok", team_id=team.id)
        assert issued.key
        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        base = model_registry.DB.manager.Base
        with model_registry.DB.manager._get_db_session() as session:
            if lapse == "expired":
                db = UserTeamModel.DB(base)
                session.query(db).filter(
                    db.user_id == member.id, db.team_id == team.id
                ).update({db.expires_at: past}, synchronize_session=False)
            else:
                db = TeamModel.DB(base)
                session.query(db).filter(db.id == team.id).update(
                    {db.deleted_at: past}, synchronize_session=False
                )
        with pytest.raises(HTTPException) as excinfo:
            self._issue(model_registry, member.id, name="lapsed", team_id=team.id)
        assert excinfo.value.status_code == 403

    # -- team keys are a team admin's to manage -----------------------------

    def _team_with_member(self, server: Any, admin: Any) -> Any:
        """A new team ``admin`` administers, and a plain member of it."""
        from zephyrex.testing.factories import (
            add_user_to_team,
            create_team,
            create_user,
        )

        team = create_team(server, admin.id, name=f"keys {uuid.uuid4().hex[:8]}")
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        return team, member

    def test_a_plain_member_cannot_manage_the_teams_keys(
        self, server, model_registry, admin_a
    ):
        """A team key speaks for the team to ``/validate``'s consumers:
        membership alone neither mints one (for the team, or for oneself on
        the team) nor rotates nor revokes the team's."""
        team, member = self._team_with_member(server, admin_a)
        for scope in ({"team_id": team.id}, {"user_id": member.id, "team_id": team.id}):
            with pytest.raises(HTTPException) as excinfo:
                self._issue(model_registry, member.id, **scope)
            assert excinfo.value.status_code == 403, scope
        issued = self._issue(model_registry, admin_a.id, team_id=team.id)
        as_member = self._manager(model_registry, member.id)

        with pytest.raises(HTTPException) as rotating:
            as_member.rotate_key(issued.id)
        with pytest.raises(HTTPException) as revoking:
            as_member.revoke_key(issued.id)
        over_http = server.delete(
            f"{API_KEYS}/{issued.id}", headers=_bearer(member.jwt)
        )

        assert rotating.value.status_code == 403
        assert revoking.value.status_code == 403
        assert over_http.status_code == 403, over_http.text
        assert self._is_valid(model_registry, issued.key)

    def test_a_team_admin_issues_rotates_and_revokes_the_teams_keys(
        self, server, model_registry, admin_a
    ):
        team, _ = self._team_with_member(server, admin_a)
        as_admin = self._manager(model_registry, admin_a.id)
        issued = self._issue(model_registry, admin_a.id, team_id=team.id)

        rotated = as_admin.rotate_key(issued.id)
        assert not self._is_valid(model_registry, issued.key)
        assert self._is_valid(model_registry, rotated.key)
        as_admin.revoke_key(rotated.id)
        assert not self._is_valid(model_registry, rotated.key)

    def test_a_demoted_admin_may_only_give_up_their_own_team_key(
        self, server, model_registry, admin_a
    ):
        """An admin's own key on the team outlives their demotion; they may
        no longer rotate it (that mints), but may still revoke it."""
        from zephyrex.logic.BLL_Auth import UserTeamModel
        from zephyrex.testing.factories import add_user_to_team, create_user

        team, _ = self._team_with_member(server, admin_a)
        owner = create_user(server)
        add_user_to_team(server, owner.id, team.id, env("ADMIN_ROLE_ID"))
        issued = self._issue(
            model_registry, owner.id, user_id=owner.id, team_id=team.id
        )
        db = UserTeamModel.DB(model_registry.DB.manager.Base)
        with model_registry.DB.manager._get_db_session() as session:
            session.query(db).filter(
                db.user_id == owner.id, db.team_id == team.id
            ).update({db.role_id: env("USER_ROLE_ID")}, synchronize_session=False)
        as_owner = self._manager(model_registry, owner.id)

        with pytest.raises(HTTPException) as rotating:
            as_owner.rotate_key(issued.id)
        assert rotating.value.status_code == 403
        as_owner.revoke_key(issued.id)
        assert not self._is_valid(model_registry, issued.key)

    def _members_team_key(self, server: Any, model_registry: Any, admin: Any) -> Any:
        """A team ``admin`` administers, a plain member of it, and a key of
        the member's own on the team (ROOT mints it, standing in for one
        minted while they were an admin)."""
        team, member = self._team_with_member(server, admin)
        issued = self._issue(
            model_registry, env("ROOT_ID"), user_id=member.id, team_id=team.id
        )
        assert self._is_valid(model_registry, issued.key)
        return team, member, issued

    def test_a_team_admin_may_revoke_but_not_rotate_a_members_team_key(
        self, server, model_registry, admin_a
    ):
        """Revoking only gives authority up, so the team's admin may revoke
        a member's key on the team; rotating mints, so it stays with the
        holder. Another plain member may do neither."""
        from zephyrex.testing.factories import add_user_to_team, create_user

        team, _, issued = self._members_team_key(server, model_registry, admin_a)
        other = create_user(server)
        add_user_to_team(server, other.id, team.id, env("USER_ROLE_ID"))
        as_admin = self._manager(model_registry, admin_a.id)

        with pytest.raises(HTTPException) as by_member:
            self._manager(model_registry, other.id).revoke_key(issued.id)
        with pytest.raises(HTTPException) as rotating:
            as_admin.rotate_key(issued.id)
        assert by_member.value.status_code == 403
        assert rotating.value.status_code == 403
        assert self._is_valid(model_registry, issued.key)

        as_admin.revoke_key(issued.id)
        assert not self._is_valid(model_registry, issued.key)

    @staticmethod
    def _set_membership(
        model_registry: Any, user_id: str, team_id: str, enabled: bool
    ) -> None:
        from zephyrex.logic.BLL_Auth import UserTeamModel

        db = UserTeamModel.DB(model_registry.DB.manager.Base)
        with model_registry.DB.manager._get_db_session() as session:
            session.query(db).filter(
                db.user_id == user_id, db.team_id == team_id
            ).update({db.enabled: enabled}, synchronize_session=False)

    def test_a_members_team_key_stops_speaking_for_the_team_when_they_leave(
        self, server, model_registry, admin_a
    ):
        """A user's key on a team validates only while they belong to it:
        once they leave, ``/validate`` and the bearer path refuse it at once,
        with no one revoking it; re-added, it is theirs again."""
        team, member, issued = self._members_team_key(server, model_registry, admin_a)
        assert server.get("/v1/user", headers=_bearer(issued.key)).status_code == 200

        self._set_membership(model_registry, member.id, team.id, enabled=False)
        assert not self._is_valid(model_registry, issued.key)
        assert server.get("/v1/user", headers=_bearer(issued.key)).status_code == 401

        self._set_membership(model_registry, member.id, team.id, enabled=True)
        assert self._is_valid(model_registry, issued.key)

    def test_a_revoked_key_stays_revoked_when_its_user_is_re_added(
        self, server, model_registry, admin_a
    ):
        team, member, issued = self._members_team_key(server, model_registry, admin_a)
        self._set_membership(model_registry, member.id, team.id, enabled=False)
        self._manager(model_registry, admin_a.id).revoke_key(issued.id)
        self._set_membership(model_registry, member.id, team.id, enabled=True)
        assert not self._is_valid(model_registry, issued.key)

    # -- direct CRUD creation ----------------------------------------------

    def test_direct_crud_post_has_no_route(self, server, admin_a):
        response = server.post(
            API_KEYS,
            json={"api_key": {"name": "direct"}},
            headers=_bearer(admin_a.jwt),
        )
        assert response.status_code == 405, response.text

    def test_direct_bll_create_refused_for_non_root(self, model_registry, admin_a):
        with pytest.raises(HTTPException) as excinfo:
            self._manager(model_registry, admin_a.id).create(name="direct")
        assert excinfo.value.status_code == 403

    # -- role escalation ---------------------------------------------------

    def test_non_root_cannot_assign_role(self, model_registry, admin_a):
        with pytest.raises(HTTPException) as excinfo:
            self._issue(model_registry, admin_a.id, role_id=env("ADMIN_ROLE_ID"))
        assert excinfo.value.status_code == 403

    def test_root_can_assign_role(self, model_registry):
        issued = self._issue(
            model_registry, env("ROOT_ID"), role_id=env("USER_ROLE_ID")
        )
        record = self._manager(model_registry, env("ROOT_ID")).validate_key(issued.key)
        assert record is not None
        assert record.role_id == env("USER_ROLE_ID")

    # -- issued keys authenticate requests ---------------------------------

    def test_extension_registers_core_resolver(self):
        assert resolve_api_key_principal_slot

    def test_core_resolver_maps_issued_key_and_ignores_jwts(
        self, model_registry, admin_a
    ):
        issued = self._issue(model_registry, admin_a.id)
        resolve = UserManager._resolve_issued_api_key
        assert resolve(model_registry, (None, issued.key)) == admin_a.id
        assert resolve(model_registry, (issued.key, "unused")) == admin_a.id
        assert resolve(model_registry, (None, admin_a.jwt)) is None
        assert resolve(model_registry, (None, "unknown-key")) is None

    def test_issued_key_authenticates_as_its_user(
        self, server, model_registry, admin_a
    ):
        issued = self._issue(model_registry, admin_a.id)
        response = server.get("/v1/user", headers=_bearer(issued.key))
        assert response.status_code == 200, response.text
        assert response.json()["user"]["id"] == admin_a.id

    def test_issued_key_authenticates_via_x_api_key_header(
        self, server, model_registry, admin_a
    ):
        issued = self._issue(model_registry, admin_a.id)
        response = server.get("/v1/user", headers={"X-API-Key": issued.key})
        assert response.status_code == 200, response.text
        assert response.json()["user"]["id"] == admin_a.id

    def test_revoked_key_does_not_authenticate(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a.id)
        self._manager(model_registry, admin_a.id).revoke_key(issued.id)
        response = server.get("/v1/user", headers=_bearer(issued.key))
        assert response.status_code == 401, response.text

    def test_expired_key_does_not_authenticate(self, server, model_registry, admin_a):
        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        issued = self._issue(model_registry, admin_a.id, expires_at=past)
        response = server.get("/v1/user", headers=_bearer(issued.key))
        assert response.status_code == 401, response.text

    def test_team_only_key_does_not_authenticate_a_user(
        self, server, model_registry, admin_a, team_a
    ):
        issued = self._issue(model_registry, admin_a.id, team_id=team_a.id)
        record = self._manager(model_registry, env("ROOT_ID")).validate_key(issued.key)
        assert record is not None
        assert record.user_id is None
        assert record.team_id == team_a.id

        response = server.get("/v1/user", headers=_bearer(issued.key))
        assert response.status_code == 401, response.text

# SPDX-License-Identifier: AGPL-3.0-or-later
"""An account deleting itself erases what extensions hold about it first:
every registered eraser runs, a failed one keeps the account (so the user
can try again), and deleting stops before anything is erased when the
request's If-Match is stale."""

from typing import Any, Dict, List

import uuid

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_session.BLL_Session import SessionModel
from zephyrex.extensions.privacy import Erasure
from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth.user import UserCredentialModel
from zephyrex.testing.factories import create_user, current_if_match


class TestErasureOnAccountDeletion(ExtensionServerMixin):
    extension_class = EXT_Privacy

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @pytest.fixture
    def erased(self) -> Any:
        """A test eraser recording whom it erased, removed afterwards."""
        calls: List[str] = []
        state = {"fail": False}

        def eraser(user_id: str, model_registry: Any) -> None:
            assert model_registry is not None
            if state["fail"]:
                raise RuntimeError("storage unavailable")
            calls.append(user_id)

        # Named for this extension, which the test server loads.
        saved = Erasure._ERASERS.get("privacy")
        Erasure.register_eraser("privacy", eraser)
        yield calls, state
        Erasure._ERASERS.pop("privacy", None)
        if saved is not None:
            Erasure._ERASERS["privacy"] = saved

    def test_a_failed_eraser_takes_back_its_own_writes(self, server):
        """Each eraser is a unit of work: one that fails midway leaves its
        rows as they were."""
        from zephyrex.lib.Environment import env
        from zephyrex.logic.BLL_Auth import TeamManager

        registry = server.app.state.model_registry
        name = f"half-erased-{uuid.uuid4().hex[:8]}"

        def eraser(user_id: str, model_registry: Any) -> None:
            TeamManager(
                model_registry=model_registry, requester_id=env("ROOT_ID")
            ).create(name=name)
            raise RuntimeError("storage unavailable midway")

        saved = Erasure._ERASERS.get("privacy")
        Erasure.register_eraser("privacy", eraser)
        try:
            user = create_user(server)
            headers = {
                **self._headers(user),
                **current_if_match(server, "/v1/user", self._headers(user)),
            }
            assert server.delete("/v1/user", headers=headers).status_code == 500
        finally:
            Erasure._ERASERS.pop("privacy", None)
            if saved is not None:
                Erasure._ERASERS["privacy"] = saved
        teams = TeamManager(model_registry=registry, requester_id=env("ROOT_ID"))
        assert teams.list(name=name) == []

    def test_an_eraser_that_awaits_an_ability_erases(self, server):
        """An eraser driving an async call through the sync bridge, whose
        database work runs on another thread (as a provider's steps do),
        after a write of its own: both join its unit and commit. It answered
        500 and kept the account (Zephyreader's recordings, payment's
        end_billing): the worker's first session raised, bound to the thread."""
        import asyncio

        from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run
        from zephyrex.logic.BLL_Auth import TeamManager

        registry = server.app.state.model_registry
        own, bridged = (f"eraser-{uuid.uuid4().hex[:8]}" for _ in range(2))

        def teams(model_registry: Any) -> Any:
            return TeamManager(
                model_registry=model_registry, requester_id=env("ROOT_ID")
            )

        async def ability(model_registry: Any) -> None:
            await asyncio.to_thread(teams(model_registry).create, name=bridged)

        def eraser(user_id: str, model_registry: Any) -> None:
            teams(model_registry).create(name=own)
            _cache_sync_run(ability(model_registry), timeout=None)

        saved = Erasure._ERASERS.get("privacy")
        Erasure.register_eraser("privacy", eraser)
        try:
            user = create_user(server)
            headers = {
                **self._headers(user),
                **current_if_match(server, "/v1/user", self._headers(user)),
            }
            response = server.delete("/v1/user", headers=headers)
        finally:
            Erasure._ERASERS.pop("privacy", None)
            if saved is not None:
                Erasure._ERASERS["privacy"] = saved
        assert response.status_code in (200, 204), response.text
        assert len(teams(registry).list(name=own)) == 1
        assert len(teams(registry).list(name=bridged)) == 1

    def test_a_failed_eraser_keeps_the_account(self, server, erased):
        calls, state = erased
        user = create_user(server)
        state["fail"] = True
        headers = {
            **self._headers(user),
            **current_if_match(server, "/v1/user", self._headers(user)),
        }
        response = server.delete("/v1/user", headers=headers)
        assert response.status_code == 500, response.text
        assert "kept" in response.json()["detail"]
        assert server.get("/v1/user", headers=self._headers(user)).status_code == 200
        assert calls == []

    def test_a_stale_request_erases_nothing(self, server, erased):
        calls, _ = erased
        user = create_user(server)
        stale = {**self._headers(user), "If-Match": '"2000-01-01T00:00:00"'}
        response = server.delete("/v1/user", headers=stale)
        assert response.status_code == 412, response.text
        assert calls == []

    def test_deleting_an_account_erases_it_everywhere_first(self, server, erased):
        calls, _ = erased
        user = create_user(server)
        headers = {
            **self._headers(user),
            **current_if_match(server, "/v1/user", self._headers(user)),
        }
        response = server.delete("/v1/user", headers=headers)
        assert response.status_code in (200, 204), response.text
        assert calls == [user.id]

    def test_deleting_an_account_erases_its_sign_in_records(self, server, erased):
        """Its sessions are revoked, so a token stops working at once, and
        deleted with its credentials: nothing of them stays live to keep the
        account's row from being purged."""
        user = create_user(server)
        headers = {
            **self._headers(user),
            **current_if_match(server, "/v1/user", self._headers(user)),
        }
        assert server.delete("/v1/user", headers=headers).status_code in (200, 204)

        registry = server.app.state.model_registry
        base = registry.DB.manager.Base
        for model in (SessionModel, UserCredentialModel):
            db = model.DB(base)
            # Count only the live ones (ROOT's reads are live; the filter is
            # kept as a guard).
            live = db.list(
                requester_id=env("ROOT_ID"),
                model_registry=registry,
                filters=[db.user_id == user.id, db.deleted_at.is_(None)],
            )
            assert not live, model.__name__
        SessionDB = SessionModel.DB(base)
        sessions = SessionDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[SessionDB.user_id == user.id],
            include_deleted=True,
        )
        assert sessions and all(row["revoked"] for row in sessions)

    def test_an_extension_the_app_did_not_load_erases_nothing(self, server, erased):
        calls, _ = erased
        ran: List[str] = []
        Erasure.register_eraser(
            "not_loaded_here", lambda user_id, model_registry: ran.append(user_id)
        )
        try:
            user = create_user(server)
            headers = {
                **self._headers(user),
                **current_if_match(server, "/v1/user", self._headers(user)),
            }
            assert server.delete("/v1/user", headers=headers).status_code in (200, 204)
            assert ran == [] and calls == [user.id]
        finally:
            Erasure._ERASERS.pop("not_loaded_here", None)

    # Every deletion path erases, not only an account deleting itself.

    @staticmethod
    def _alive(server, user) -> bool:
        response = server.get(
            "/v1/user", headers={"Authorization": f"Bearer {user.jwt}"}
        )
        return bool(response.status_code == 200)

    def test_an_admin_deletion_erases_the_account_once(self, server, erased):
        from zephyrex.logic.BLL_Auth import UserManager

        calls, _ = erased
        user = create_user(server)
        registry = server.app.state.model_registry
        UserManager(model_registry=registry, requester_id=env("ROOT_ID")).delete(
            id=user.id
        )
        assert calls == [user.id]
        assert not self._alive(server, user)

    def test_a_failed_eraser_keeps_an_admin_deleted_account(self, server, erased):
        from fastapi import HTTPException

        from zephyrex.logic.BLL_Auth import UserManager

        calls, state = erased
        user = create_user(server)
        state["fail"] = True
        registry = server.app.state.model_registry
        with pytest.raises(HTTPException) as refused:
            UserManager(model_registry=registry, requester_id=env("ROOT_ID")).delete(
                id=user.id
            )
        assert refused.value.status_code == 500
        assert "kept" in str(refused.value.detail)
        assert calls == [] and self._alive(server, user)

    def test_a_deletion_outside_the_manager_erases_after(self, server, erased):
        """SCIM-style: the row is deleted at the database layer and the
        deletion reported; the erasers run then."""
        from zephyrex.logic.BLL_Auth import account_deleted
        from zephyrex.logic.BLL_Auth.user import UserModel

        calls, _ = erased
        user = create_user(server)
        registry = server.app.state.model_registry
        db = UserModel.DB(registry.DB.manager.Base)
        db.delete(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[db.id == user.id],
        )
        account_deleted(user.id, registry)
        assert calls == [user.id]

    def test_a_failed_erasure_after_deleting_is_logged_not_raised(self, server, erased):
        from zephyrex.lib.Logging import logger
        from zephyrex.logic.BLL_Auth import account_deleted

        calls, state = erased
        user = create_user(server)
        state["fail"] = True
        errors: List[str] = []
        sink = logger.add(errors.append, level="ERROR", format="{message}")
        try:
            account_deleted(user.id, server.app.state.model_registry)
        finally:
            logger.remove(sink)
        assert calls == []
        assert any(
            "Erasure after deleting" in line and user.id in line for line in errors
        )

    def test_a_user_cannot_erase_someone_elses_account(self, server, erased):
        from fastapi import HTTPException

        from zephyrex.logic.BLL_Auth import UserManager

        calls, _ = erased
        mallory, victim = create_user(server), create_user(server)
        registry = server.app.state.model_registry
        with pytest.raises(HTTPException) as refused:
            UserManager(model_registry=registry, requester_id=mallory.id).delete(
                id=victim.id
            )
        assert refused.value.status_code == 403
        assert calls == [] and self._alive(server, victim)

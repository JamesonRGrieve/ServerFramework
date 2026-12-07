# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deleting an account says what retention keeps of it.

``DELETE /v1/user`` answered 204 with no body: a deleted user was not told
that some of their data stays, nor until when. It now answers 200 with
``{"retained": {eraser: due}}``, ``due`` an ISO 8601 UTC time or
``"forever"``, and ``{}`` when nothing is kept. A server-side deletion of
another account gets the same map from ``UserManager.delete_account``.

A legal hold keeps back every eraser, but a deleted user is never told of a
hold: a held user's answer is the one an unheld user's would be.

With ``PRIVACY_ERASURE=off`` nothing is erased, so every loaded data eraser
is answered ``"forever"``, as the erasure report says, never ``{}``."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_session import BLL_Session  # noqa: F401  (signs out)
from zephyrex.extensions.privacy import BLL_Retention, Erasure, Retention
from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_user, current_if_match


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestDeletionSaysWhatIsRetained(ExtensionServerMixin):
    extension_class = EXT_Privacy

    @pytest.fixture
    def erased(self) -> Iterator[List[str]]:
        """A data eraser, named for the loaded extension, recording whom it
        erased; removed afterwards."""
        calls: List[str] = []
        saved = Erasure._ERASERS.get("privacy")
        Erasure.register_eraser(
            "privacy", lambda user_id, registry: calls.append(user_id)
        )
        yield calls
        Erasure._ERASERS.pop("privacy", None)
        if saved is not None:
            Erasure._ERASERS["privacy"] = saved

    @staticmethod
    def _delete(server: Any, user: Any) -> Dict[str, Any]:
        headers = {
            **_headers(user),
            **current_if_match(server, "/v1/user", _headers(user)),
        }
        response = server.delete("/v1/user", headers=headers)
        assert response.status_code == 200, response.text
        body: Dict[str, Any] = response.json()
        return body

    @staticmethod
    def _hold(server: Any, user: Any) -> None:
        BLL_Retention.place_hold(
            server.app.state.model_registry,
            user.id,
            reason="litigation",
            by=env("ROOT_ID"),
        )

    @staticmethod
    def _manager(server: Any, requester_id: str) -> Any:
        from zephyrex.logic.BLL_Auth import UserManager

        return UserManager(
            model_registry=server.app.state.model_registry,
            requester_id=requester_id,
        )

    def test_nothing_retained_answers_an_empty_map(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        user = create_user(server)
        assert self._delete(server, user) == {"retained": {}}
        assert erased == [user.id]  # erased now, so nothing to report

    def test_a_retention_period_answers_its_iso_due_time(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=30")
        user = create_user(server)
        before = datetime.now(timezone.utc)
        retained = self._delete(server, user)["retained"]

        assert set(retained) == {"privacy"}
        due = datetime.fromisoformat(retained["privacy"])
        assert due.utcoffset() == timedelta(0)  # aware, UTC
        assert before + timedelta(days=30) <= due <= before + timedelta(days=31)
        assert erased == []

    def test_forever_answers_forever(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=forever")
        user = create_user(server)
        assert self._delete(server, user) == {"retained": {"privacy": "forever"}}

    def test_a_held_user_is_not_told_of_the_hold(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The hold keeps the data back (it is recorded as pending), but the
        answer is an unheld user's: here, nothing kept."""
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        held, unheld = create_user(server), create_user(server)
        self._hold(server, held)

        answer = self._delete(server, held)
        assert answer == self._delete(server, unheld) == {"retained": {}}
        assert held.id not in erased
        registry = server.app.state.model_registry
        assert "privacy" in BLL_Retention.retained_for(held.id, registry)

    def test_a_held_user_with_retention_is_told_only_the_retention(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=forever")
        held, unheld = create_user(server), create_user(server)
        self._hold(server, held)
        assert (
            self._delete(server, held)
            == self._delete(server, unheld)
            == {"retained": {"privacy": "forever"}}
        )

    def test_a_server_side_deletion_gets_the_same_map(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=forever")
        held, unheld = create_user(server), create_user(server)
        self._hold(server, held)
        root = self._manager(server, env("ROOT_ID"))
        for user in (held, unheld):
            assert root.delete_account(id=user.id) == {
                "retained": {"privacy": "forever"}
            }

    def test_a_user_cannot_delete_another_account(
        self, server: Any, erased: List[str]
    ) -> None:
        caller, other = create_user(server), create_user(server)
        with pytest.raises(HTTPException) as refused:
            self._manager(server, caller.id).delete_account(id=other.id)
        assert refused.value.status_code == 403
        assert erased == []

    def test_erasure_off_answers_every_data_eraser_forever(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Off erases nothing and records nothing pending: all of it stays,
        and the answer says so rather than ``{}``."""
        monkeypatch.setenv(Retention.MODE_SETTING, "off")
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        user = create_user(server)
        retained = self._delete(server, user)["retained"]
        assert retained.get("privacy") == "forever"
        assert set(retained.values()) == {"forever"}
        for signing_out in Erasure.sign_in_erasers():
            assert signing_out not in retained  # the sign-in records go
        assert erased == []

    def test_erasure_off_answers_what_the_erasure_report_says(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both read the same eraser registry: they cannot disagree."""
        monkeypatch.setenv(Retention.MODE_SETTING, "off")
        registry = server.app.state.model_registry
        reported = Erasure.erase_user(create_user(server).id, registry).retained
        answered = self._delete(server, create_user(server))["retained"]
        assert answered == reported

    def test_erasure_off_answers_a_held_user_the_same(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.MODE_SETTING, "off")
        held, unheld = create_user(server), create_user(server)
        self._hold(server, held)
        assert self._delete(server, held) == self._delete(server, unheld)


def _expired_cookies(set_cookies: List[str]) -> Dict[str, str]:
    """The cookies these Set-Cookie headers expire (Max-Age=0), by name."""
    expired: Dict[str, str] = {}
    for header in set_cookies:
        name = header.split("=", 1)[0].strip()
        if "max-age=0" in header.lower().replace(" ", ""):
            expired[name] = header
    return expired


class TestDeletionSignsTheAccountOut(ExtensionServerMixin):
    """A user deleting their account is signed out as a logout signs out:
    the client's shell ends its session hooks when the CSRF cookie goes."""

    extension_class = EXT_Privacy

    def test_a_self_deletion_expires_both_session_cookies(self, server: Any) -> None:
        from zephyrex.lib.SessionCookies import CSRF_COOKIE, SESSION_COOKIE

        user = create_user(server)
        headers = {
            **_headers(user),
            **current_if_match(server, "/v1/user", _headers(user)),
        }
        response = server.delete("/v1/user", headers=headers)
        assert response.status_code == 200, response.text

        expired = _expired_cookies(response.headers.get_list("set-cookie"))
        assert set(expired) >= {SESSION_COOKIE, CSRF_COOKIE}, expired
        for header in expired.values():  # as they were set: so they match
            assert "path=/" in header.lower(), header

    def test_the_deleted_user_s_old_bearer_is_refused(self, server: Any) -> None:
        """Server-side too, not only the cookie: the sessions are revoked."""
        user = create_user(server)
        headers = {
            **_headers(user),
            **current_if_match(server, "/v1/user", _headers(user)),
        }
        assert server.delete("/v1/user", headers=headers).status_code == 200
        assert server.get("/v1/user", headers=_headers(user)).status_code == 401

    def test_a_server_side_deletion_of_another_keeps_the_caller_s_cookies(
        self, server: Any
    ) -> None:
        from fastapi import Response

        from zephyrex.logic.BLL_Auth import UserManager

        user = create_user(server)
        response = Response()
        UserManager(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        ).delete_account(id=user.id, response=response)
        assert response.headers.getlist("set-cookie") == []
        assert server.get("/v1/user", headers=_headers(user)).status_code == 401

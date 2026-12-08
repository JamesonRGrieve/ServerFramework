# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /v1/privacy/export``: a user exports their own data, ROOT and SYSTEM
any user's, anyone else is refused; every loaded extension's exporter has a
section; no write-only field (a credential hash or salt) ever leaves; a
legal-held user still gets everything; a failing exporter says only that it
failed; the route is rate-limited per user."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi import HTTPException, Response
from pydantic import BaseModel, Field

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.privacy import BLL_Export, BLL_Retention, Export
from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
from zephyrex.lib.Environment import env
from zephyrex.lib.SessionCookies import SESSION_COOKIE
from zephyrex.logic.BLL_Auth.user import UserCredentialModel
from zephyrex.testing.factories import create_user

ROUTE = "/v1/privacy/export"


class Note(BaseModel):
    text: str
    token_hash: str = Field(..., exclude=True)


def _secretive(user_id: str, registry: Any) -> Dict[str, Any]:
    return {
        "notes": [Note(text=f"kept for {user_id}", token_hash="SECRET-MODEL-HASH")],
        "raw": {"password_salt": "SECRET-RAW-SALT", "kept": 1},
    }


@pytest.fixture
def exporters() -> Iterator[Dict[str, Any]]:
    """Exporters registered for the test, removed (and any replaced one put
    back) afterwards."""
    saved = Export.registered_exporters()
    added: Dict[str, Any] = {}
    yield added
    for name in added:
        Export._EXPORTERS.pop(name, None)
    Export._EXPORTERS.update(saved)


def _register(exporters: Dict[str, Any], name: str, fn: Any) -> None:
    exporters[name] = fn
    Export.register_exporter(name, fn)


def _field(row: Any, name: str) -> Any:
    """A field of a listed row: a dict or a model."""
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


class TestTheFileName:
    MOMENT = datetime(2026, 12, 7, 23, 59, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "app, name",
        [
            ("Cule Family/Tree", "Cule-Family-Tree"),
            ('a"b;c', "a-b-c"),
            ("..", "zephyrex"),
            ("", "zephyrex"),
        ],
    )
    def test_the_apps_name_made_safe(self, app: str, name: str) -> None:
        assert BLL_Export.export_filename(self.MOMENT, app) == (
            f"{name}-data-export-2026-12-07.json"
        )


class TestRegistering:
    def test_the_account_section_is_the_cores(self) -> None:
        with pytest.raises(ValueError, match="account"):
            Export.register_exporter(Export.ACCOUNT, lambda u, r: {})

    def test_an_exporter_is_callable(self) -> None:
        with pytest.raises(TypeError):
            Export.register_exporter("x", 42)  # type: ignore[arg-type]


class TestPortable:
    def test_secrets_leave_dicts_at_any_depth(self) -> None:
        value = {"a": [{"secret": 1, "b": {"secret": 2, "c": 3}}], "secret": 4}
        assert Export.portable(value, frozenset({"secret"})) == {"a": [{"b": {"c": 3}}]}

    def test_a_models_write_only_fields_are_left_out(self) -> None:
        assert Export.portable(Note(text="t", token_hash="h"), frozenset()) == {
            "text": "t"
        }

    def test_a_models_plain_field_is_kept_when_another_models_is_secret(
        self,
    ) -> None:
        """``token_hash`` is write-only on Note, not on Receipt: Receipt's is
        exported, and Note's is not."""

        class Receipt(BaseModel):
            token_hash: str
            extra: Dict[str, Any] = {}

        secrets = frozenset({"token_hash"})
        assert Export.portable(
            [
                Receipt(token_hash="shown", extra={"token_hash": "raw"}),
                Note(text="t", token_hash="h"),
            ],
            secrets,
        ) == [{"token_hash": "shown", "extra": {}}, {"text": "t"}]

    def test_the_write_only_names_come_from_the_apps_models(self) -> None:
        registry = SimpleNamespace(bound_models=[Note, SimpleNamespace()])
        assert Export.secret_field_names(registry) == frozenset({"token_hash"})


class TestTheExportRoute(ExtensionServerMixin):
    extension_class = EXT_Privacy

    @staticmethod
    def _registry(server: Any) -> Any:
        return server.app.state.model_registry

    @staticmethod
    def _get(server: Any, user: Any, user_id: Optional[str] = None) -> Any:
        params = {"user_id": user_id} if user_id else None
        return server.get(
            ROUTE, headers={"Authorization": f"Bearer {user.jwt}"}, params=params
        )

    def _as(self, server: Any, requester_id: str, user_id: str) -> Any:
        return BLL_Export.PrivacyExportManager(
            model_registry=self._registry(server), requester_id=requester_id
        ).export_route(response=Response(), user_id=user_id)

    def test_a_cookie_alone_downloads_it_as_a_file(self, server: Any) -> None:
        """A plain download link: GET with the session cookie, no
        Authorization header and no CSRF token."""
        user = create_user(server)
        server.cookies.clear()
        response = server.get(ROUTE, headers={"Cookie": f"{SESSION_COOKIE}={user.jwt}"})
        assert response.status_code == 200, response.text
        exported = datetime.fromisoformat(response.json()["exported_at"])
        assert response.headers["content-disposition"] == (
            f'attachment; filename="{BLL_Export.export_filename(exported)}"'
        )
        assert response.headers["content-disposition"].endswith(
            f'-data-export-{exported.date().isoformat()}.json"'
        )
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["user_id"] == user.id

    def test_no_cookie_no_header_no_download(self, server: Any) -> None:
        server.cookies.clear()
        response = server.get(ROUTE, headers={"Cookie": f"{SESSION_COOKIE}=forged"})
        assert response.status_code == 401
        assert "content-disposition" not in response.headers

    def test_a_user_exports_their_own_data(
        self, server: Any, exporters: Dict[str, Any]
    ) -> None:
        _register(exporters, "privacy", lambda user_id, registry: {"mine": user_id})
        user = create_user(server)
        response = self._get(server, user)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["user_id"] == user.id
        assert body["sections"]["account"]["id"] == user.id
        assert body["sections"]["account"]["email"] == user.email
        assert body["sections"]["privacy"] == {"mine": user.id}

    def test_naming_themselves_is_the_same(self, server: Any) -> None:
        user = create_user(server)
        response = self._get(server, user, user.id)
        assert response.status_code == 200, response.text
        assert response.json()["user_id"] == user.id

    def test_another_users_data_is_refused(self, server: Any) -> None:
        user, other = create_user(server), create_user(server)
        response = self._get(server, user, other.id)
        assert response.status_code == 403, response.text
        assert other.email not in response.text

    def test_no_token_no_export(self, server: Any) -> None:
        assert server.get(ROUTE).status_code == 401

    @pytest.mark.parametrize("requester", ["ROOT_ID", "SYSTEM_ID"])
    def test_root_and_system_export_any_user(self, server: Any, requester: str) -> None:
        user = create_user(server)
        export = self._as(server, env(requester), user.id)
        assert export.user_id == user.id
        assert export.sections["account"]["email"] == user.email

    def test_a_deleted_account_has_nothing_to_export(self, server: Any) -> None:
        from zephyrex.logic.BLL_Auth import UserManager

        user = create_user(server)
        UserManager(
            model_registry=self._registry(server), requester_id=env("ROOT_ID")
        ).delete(id=user.id)
        with pytest.raises(HTTPException) as refused:
            self._as(server, env("ROOT_ID"), user.id)
        assert refused.value.status_code == 404

    def test_no_secret_leaves(self, server: Any, exporters: Dict[str, Any]) -> None:
        _register(exporters, "privacy", _secretive)
        user = create_user(server)
        registry = self._registry(server)
        assert "password_salt" in Export.secret_field_names(registry)
        db = UserCredentialModel.DB(registry.DB.manager.Base)
        credentials = db.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[db.user_id == user.id],
        )
        stored = [
            value
            for row in credentials or []
            for value in (_field(row, "password_hash"), _field(row, "password_salt"))
            if value
        ]
        assert stored  # the account has a credential worth leaking

        response = self._get(server, user)
        assert response.status_code == 200, response.text
        for secret in [*stored, "SECRET-MODEL-HASH", "SECRET-RAW-SALT"]:
            assert secret not in response.text
        for name in ("token_hash", "password_salt", "password_hash"):
            assert f'"{name}"' not in response.text
        section = response.json()["sections"]["privacy"]
        assert section["notes"] == [{"text": f"kept for {user.id}"}]
        assert section["raw"] == {"kept": 1}

    def test_a_held_user_gets_everything(
        self, server: Any, exporters: Dict[str, Any]
    ) -> None:
        _register(exporters, "privacy", lambda user_id, registry: {"mine": user_id})
        user = create_user(server)
        before = self._get(server, user).json()["sections"]
        BLL_Retention.place_hold(
            self._registry(server), user.id, "subpoena 2026-117", env("ROOT_ID")
        )
        held = self._get(server, user)
        assert held.status_code == 200, held.text
        assert held.json()["sections"] == before
        # The account and the test's section, beside any loaded extension's
        # (auth_session's, a core companion here).
        assert {"account", "privacy"} <= set(before)
        # Nor does ROOT's export of them hold anything back.
        assert self._as(server, env("ROOT_ID"), user.id).sections == before

    def test_a_failing_exporter_says_only_that_it_failed(
        self, server: Any, exporters: Dict[str, Any]
    ) -> None:
        def broken(user_id: str, registry: Any) -> Any:
            raise RuntimeError("connect failed: password=hunter2")

        _register(exporters, "privacy", broken)
        user = create_user(server)
        response = self._get(server, user)
        assert response.status_code == 200, response.text
        sections = response.json()["sections"]
        assert sections["privacy"] == {"_error": Export.EXPORT_FAILED}
        assert sections["account"]["id"] == user.id
        assert "hunter2" not in response.text

    def test_an_extension_the_app_did_not_load_has_no_section(
        self, server: Any, exporters: Dict[str, Any]
    ) -> None:
        calls: List[str] = []
        _register(exporters, "not_loaded_here", lambda u, r: calls.append(u))
        user = create_user(server)
        response = self._get(server, user)
        assert response.status_code == 200, response.text
        assert "not_loaded_here" not in response.json()["sections"]
        assert calls == []

    def test_the_export_is_rate_limited_per_user(self, server: Any) -> None:
        user, other = create_user(server), create_user(server)
        limit = int(BLL_Export.EXPORT_RATE_LIMIT.split("/")[0])
        for _ in range(limit):
            assert self._get(server, user).status_code == 200
        # Naming themselves is the same route, the same count.
        assert self._get(server, user, user.id).status_code == 429
        assert self._get(server, other).status_code == 200

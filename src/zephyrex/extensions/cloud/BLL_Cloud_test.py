# SPDX-License-Identifier: AGPL-3.0-or-later
"""The /v1/cloud routes and the delegated Google Drive provider: Drive's
query and file shapes, the refusals a user can act on (not signed in with
Google, a sign-in without Drive access, Google refusing the token), that the
deployment's own object stores are never served, and Google refusing a
token (against a stand-in; for real with ZEPHYREX_TEST_LIVE=1)."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud
from zephyrex.extensions.cloud.PRV_GoogleDrive import (
    DRIVE_READONLY_SCOPE,
    PRV_GoogleDrive,
    cloud_file,
    file_query,
)
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    InvalidInputExternalError,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.SecretEncryption import encrypt_secret
from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    carries,
    live,
    stand_in,
)
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)

# A Drive files.list answer, as Google sends it (size is a string; Docs have none).
DRIVE_PAGE: dict[str, Any] = {
    "files": [
        {
            "id": "1AbC-dEf_2",
            "name": "Keynote script",
            "mimeType": "application/vnd.google-apps.document",
            "modifiedTime": "2026-10-30T18:04:11.512Z",
            "starred": True,
        },
        {
            "id": "9zz",
            "name": "notes.md",
            "mimeType": "text/markdown",
            "modifiedTime": "2026-10-01T09:00:00.000Z",
            "size": "2048",
        },
        {
            "id": "f0",
            "name": "Talks",
            "mimeType": "application/vnd.google-apps.folder",
            "starred": False,
        },
    ]
}


GOOGLE_REFUSAL = httpx.Response(
    401,
    json={
        "error": {
            "code": 401,
            "message": "Request had invalid authentication credentials.",
            "status": "UNAUTHENTICATED",
        }
    },
)


class TestDriveShapes:
    def test_files_parse_with_sizes_stars_and_folders(self):
        parsed = [cloud_file(item).model_dump() for item in DRIVE_PAGE["files"]]
        assert parsed == [
            {
                "path": "1AbC-dEf_2",
                "name": "Keynote script",
                "mime_type": "application/vnd.google-apps.document",
                "modified_at": "2026-10-30T18:04:11.512Z",
                "size": None,
                "starred": True,
                "is_folder": False,
            },
            {
                "path": "9zz",
                "name": "notes.md",
                "mime_type": "text/markdown",
                "modified_at": "2026-10-01T09:00:00.000Z",
                "size": 2048,
                "starred": False,
                "is_folder": False,
            },
            {
                "path": "f0",
                "name": "Talks",
                "mime_type": "application/vnd.google-apps.folder",
                "modified_at": None,
                "size": None,
                "starred": False,
                "is_folder": True,
            },
        ]

    def test_query_escapes_a_search_and_scopes_a_folder(self):
        query = file_query("f0", "Bob's \\ talk")
        assert "name contains 'Bob\\'s \\\\ talk'" in query
        assert "'f0' in parents" in query
        assert "trashed = false" in query
        assert "mimeType = 'application/vnd.google-apps.document'" in query

    def test_a_folder_that_is_not_a_drive_id_is_refused(self):
        with pytest.raises(InvalidInputExternalError):
            file_query("x' or name contains '", None)

    async def test_a_token_google_refuses_is_an_auth_failure(self, stand_in):
        stand_in.on("www.googleapis.com", GOOGLE_REFUSAL)
        with pytest.raises(AuthExternalError):
            await PRV_GoogleDrive.list("not-a-real-token", "", None)
        sent = stand_in.to("www.googleapis.com")
        assert sent and carries(sent[0], "not-a-real-token")

    @live("https://www.googleapis.com")
    async def test_google_refuses_a_bogus_token(self):
        with pytest.raises(AuthExternalError):
            await PRV_GoogleDrive.list("not-a-real-token", "", None)


def _probe_files(context: ProbeContext) -> Any:
    listed = context.server.get("/v1/cloud/google_drive/files", headers=context.headers)
    assert len(listed.json()["files"]) == len(DRIVE_PAGE["files"]), listed.text
    return listed


def _probe_file(context: ProbeContext) -> Any:
    read = context.server.get(
        "/v1/cloud/google_drive/file",
        params={"path": context.entity["id"]},
        headers=context.headers,
    )
    assert read.json()["file"]["content"] == "The script.", read.text
    return read


QUERY_PROBES = {
    "CloudManager.files_route": _probe_files,
    "CloudManager.file_route": _probe_file,
}


class TestCloudRoutes(ExtensionServerMixin):
    extension_class = EXT_Cloud
    # The optional integration under test: Drive access is a sign-in through oauth_consumer.
    with_optional_extensions = ("oauth_consumer",)

    @staticmethod
    def _headers(user: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @staticmethod
    def _google_identity(server: Any, user: Any, scopes: str) -> None:
        """``user`` signed in with Google once (a configured Google client and
        an identity holding a current token with ``scopes``)."""
        from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import (
            OAuthIdentityModel,
        )
        from zephyrex.logic.BLL_Providers import (
            ProviderInstanceManager,
            ProviderInstanceSettingManager,
            ProviderManager,
        )

        registry = server.app.state.model_registry
        root_id = env("ROOT_ID")
        record = ProviderManager(model_registry=registry, requester_id=root_id).get(
            name="oauth_google"
        )
        instance = ProviderInstanceManager(
            model_registry=registry, requester_id=root_id
        ).create(
            name=f"test-google-{secrets.token_hex(4)}",
            provider_id=record.id,
            scope="root",
        )
        ProviderInstanceSettingManager(
            model_registry=registry, requester_id=root_id
        ).create(provider_instance_id=instance.id, key="client_id", value="test-client")
        IdentityDB = OAuthIdentityModel.DB(registry.DB.manager.Base)
        IdentityDB.create(
            requester_id=root_id,
            model_registry=registry,
            return_type="dto",
            override_dto=OAuthIdentityModel,
            user_id=user.id,
            provider_instance_id=str(instance.id),
            provider="google",
            issuer="https://accounts.google.com",
            subject=f"google-{secrets.token_hex(6)}",
            access_token=encrypt_secret("not-a-real-token"),
            token_expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes=scopes,
        )

    def test_query_probes_flat_with_unrelated_data(self, server, stand_in):
        """Listing and reading Drive files read the requester's own Google
        sign-ins, however many other accounts, instances and settings there
        are. Cloud keeps no table, so the probe grows those. The requester is
        a new account: a session-wide one would stay signed in with Google
        for the tests after this one."""
        requester = create_user(server)
        doc = DRIVE_PAGE["files"][0]
        files = "/drive/v3/files"
        stand_in.on(
            "www.googleapis.com", lambda _: httpx.Response(200, json=DRIVE_PAGE), files
        )
        stand_in.on(
            "www.googleapis.com",
            lambda _: httpx.Response(200, json=doc),
            f"{files}/{doc['id']}",
        )
        stand_in.on(
            "www.googleapis.com",
            lambda _: httpx.Response(200, text="The script."),
            f"{files}/{doc['id']}/export",
        )
        self._google_identity(server, requester, f"openid email {DRIVE_READONLY_SCOPE}")
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.key in QUERY_PROBES
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        grown = ("users", "provider_instances", "provider_instance_settings")
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=requester,
                team=None,
                entity=doc,
                headers=self._headers(requester),
            ),
            registry.database_manager.engine,
            [
                table
                for table in registry.database_manager.Base.metadata.sorted_tables
                if table.name in grown
            ],
        )

    def test_signed_out_is_401_and_unknown_or_system_stores_are_404(
        self, server, admin_a
    ):
        assert server.get("/v1/cloud/google_drive/files").status_code == 401
        for store in ("nextcloud", "s3", "nothing"):
            response = server.get(
                f"/v1/cloud/{store}/files", headers=self._headers(admin_a)
            )
            assert response.status_code == 404, store

    def test_never_signed_in_with_google_is_409(self, server, admin_a):
        response = server.get(
            "/v1/cloud/google_drive/files", headers=self._headers(admin_a)
        )
        assert response.status_code == 409, response.text
        assert "Sign in with google" in response.json()["detail"]["message"]

    def test_a_sign_in_without_drive_access_is_403_then_google_decides(
        self, server, admin_b, stand_in
    ):
        self._google_identity(server, admin_b, "openid email profile")
        response = server.get(
            "/v1/cloud/google_drive/files", headers=self._headers(admin_b)
        )
        assert response.status_code == 403, response.text
        assert "sign in again to allow it" in response.json()["detail"]["message"]

        stand_in.on("www.googleapis.com", GOOGLE_REFUSAL)
        self._google_identity(server, admin_b, f"openid email {DRIVE_READONLY_SCOPE}")
        refused = server.get(
            "/v1/cloud/google_drive/file",
            params={"path": "1AbC-dEf_2"},
            headers=self._headers(admin_b),
        )
        assert refused.status_code == 403, refused.text
        assert "refused your sign-in" in refused.json()["detail"]["message"]

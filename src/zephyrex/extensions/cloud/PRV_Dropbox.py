# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dropbox, through the Dropbox SDK with an access token (the instance's
API key). Paths are relative to the app's folder or the account root,
as the token's app type decides.
"""

from typing import Any, Callable, ClassVar, Dict, List, Optional, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.cloud.EXT_Cloud import AbstractCloudProvider, run_sdk_call
from zephyrex.extensions.ExternalErrors import TransientExternalError
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency, importable
from zephyrex.logic.BLL_Providers import ProviderInstanceModel


def _status(exc: BaseException) -> Optional[int]:
    """The HTTP status of Dropbox's answer: an endpoint's own error (an
    ``ApiError``: no such path, a conflict) comes as 409; the rest carry
    theirs. A connection or TLS failure has none."""
    from dropbox.exceptions import ApiError

    if isinstance(exc, ApiError):
        return 409
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _retry_after(exc: BaseException) -> Optional[float]:
    backoff = getattr(exc, "backoff", None)
    return float(backoff) if isinstance(backoff, (int, float)) else None


class PRV_Dropbox_Cloud(AbstractCloudProvider):
    name: ClassVar[str] = "dropbox"
    friendly_name: ClassVar[str] = "Dropbox"
    description: ClassVar[str] = "A Dropbox account or app folder"
    _env: ClassVar[Dict[str, Any]] = {"DROPBOX_ACCESS_TOKEN": ""}
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        InstanceSetting(
            "api_key",
            "Dropbox access token",
            env="DROPBOX_ACCESS_TOKEN",
            secret=True,
            field="api_key",
        ),
    )
    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            PIP_Dependency(
                name="dropbox",
                friendly_name="Dropbox SDK",
                semver=">=11.36.0",
                reason="Dropbox provider",
            )
        ]
    )

    @classmethod
    def _client(cls, instance: ProviderInstanceModel) -> Any:
        if not importable("dropbox"):
            raise TransientExternalError(
                "dropbox package not installed", provider=cls.name
            )
        token = cls.setting(instance, "api_key")
        if not token:
            raise TransientExternalError(
                "Dropbox access token not configured", provider=cls.name
            )
        import dropbox

        # The rotation retries and fails over, not the SDK.
        return dropbox.Dropbox(token, max_retries_on_error=0)

    @classmethod
    async def _call(cls, call: Callable[[], Any]) -> Any:
        from dropbox.exceptions import DropboxException

        return await run_sdk_call(
            call,
            provider=cls.name,
            # The SDK sends with requests, whose failures to reach Dropbox
            # (a ``RequestException``) are ``OSError``s: never an answer.
            errors=(DropboxException, OSError),
            status_of=_status,
            retry_after_of=_retry_after,
        )

    @classmethod
    async def upload(
        cls, instance: ProviderInstanceModel, path: str, content: bytes
    ) -> Dict[str, Any]:
        import dropbox

        client = cls._client(instance)
        await cls._call(
            lambda: client.files_upload(
                content, f"/{path}", mode=dropbox.files.WriteMode.overwrite
            )
        )
        return {"path": path, "size": len(content), "provider": cls.name}

    @classmethod
    async def download(cls, instance: ProviderInstanceModel, path: str) -> bytes:
        client = cls._client(instance)
        _, response = await cls._call(lambda: client.files_download(f"/{path}"))
        content: bytes = response.content
        return content

    @classmethod
    async def delete(cls, instance: ProviderInstanceModel, path: str) -> None:
        client = cls._client(instance)
        await cls._call(lambda: client.files_delete_v2(f"/{path}"))

    @classmethod
    async def list(
        cls, instance: ProviderInstanceModel, folder: str
    ) -> List[Dict[str, Any]]:
        import dropbox

        client = cls._client(instance)
        result = await cls._call(
            lambda: client.files_list_folder(f"/{folder}" if folder else "")
        )
        return [
            {
                "name": entry.name,
                "path": entry.path_display.lstrip("/"),
                "size": getattr(entry, "size", None),
                "modified": (
                    entry.server_modified.isoformat()
                    if getattr(entry, "server_modified", None)
                    else None
                ),
                "is_folder": isinstance(entry, dropbox.files.FolderMetadata),
            }
            for entry in result.entries
        ]

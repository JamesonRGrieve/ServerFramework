# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cloud object storage: upload, download, delete and list files on Amazon
S3 (or an S3-compatible store), Azure Blob Storage, Google Cloud Storage,
Dropbox or Nextcloud.

A stored file lives with one provider, so an upload reports which
provider took it, and every other operation names its provider and runs
only on that provider's instances. A path is relative, ``/``-separated,
and may not climb out of the store's root.

Delegated providers (``AbstractDelegatedCloudProvider``: Google Drive) are
the other kind: a signed-in user's own files, reached with their own access
token, and served to that user on ``/v1/cloud`` (``BLL_Cloud``).
"""

import asyncio
import builtins
from abc import abstractmethod
from typing import Any, Callable, ClassVar, Optional, cast

from pydantic import BaseModel, Field

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    AbstractStaticProvider,
    ability,
)
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
    TransientExternalError,
    map_upstream_status,
)
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

# The largest file one upload carries in memory (bytes).
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


def object_path(path: str, *, folder: bool = False) -> str:
    """``path`` normalised to ``a/b/c``: relative, without empty, ``.`` or
    ``..`` parts. Refused when it would climb out of the store's root, or
    when it names nothing and a file is meant."""
    parts = [
        part for part in path.replace("\\", "/").split("/") if part not in ("", ".")
    ]
    if ".." in parts:
        raise InvalidInputExternalError(f"{path!r} climbs out of the store's root")
    if not parts and not folder:
        raise InvalidInputExternalError("A file path is required")
    return "/".join(parts)


def sdk_failure(
    provider: str,
    exc: BaseException,
    status: Optional[int],
    retry_after_seconds: Optional[float] = None,
) -> BaseExternalError:
    """The typed error for a store SDK's failure: by its HTTP status (see
    ``map_upstream_status``), or transient when the store never answered.
    The message names only the kind of failure and the status: an SDK's own
    text can carry the bucket, the key or a credential."""
    kind = type(exc).__name__
    if status is None:
        return TransientExternalError(f"{provider}: {kind}", provider=provider)
    return map_upstream_status(
        status,
        f"{provider}: {kind} {status}",
        provider=provider,
        retry_after_seconds=retry_after_seconds,
    )


async def run_sdk_call(
    call: Callable[[], Any],
    *,
    provider: str,
    errors: tuple[type[BaseException], ...],
    status_of: Callable[[BaseException], Optional[int]],
    retry_after_of: Callable[[BaseException], Optional[float]] = lambda _exc: None,
) -> Any:
    """A blocking store SDK call, off the event loop, its ``errors`` typed
    by ``sdk_failure`` from the status ``status_of`` reads off each (None:
    the store never answered) and, for a 429, the wait ``retry_after_of``
    reads."""
    try:
        return await asyncio.to_thread(call)
    except errors as exc:
        raise sdk_failure(provider, exc, status_of(exc), retry_after_of(exc)) from exc


class AbstractCloudProvider(AbstractStaticProvider):
    """An object store. Every ability takes the rotated instance and a
    normalised path (see ``object_path``)."""

    name: ClassVar[str] = ""
    friendly_name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    _abilities: ClassVar[set[str]] = {
        "upload_file",
        "download_file",
        "delete_file",
        "list_files",
    }
    _env: ClassVar[dict[str, Any]] = {}

    @classmethod
    @abstractmethod
    async def upload(
        cls, instance: ProviderInstanceModel, path: str, content: bytes
    ) -> dict[str, Any]:
        """Store ``content`` at ``path``, replacing what is there."""

    @classmethod
    @abstractmethod
    async def download(cls, instance: ProviderInstanceModel, path: str) -> bytes:
        """The content stored at ``path``."""

    @classmethod
    @abstractmethod
    async def delete(cls, instance: ProviderInstanceModel, path: str) -> None:
        """Remove ``path``."""

    @classmethod
    @abstractmethod
    async def list(
        cls, instance: ProviderInstanceModel, folder: str
    ) -> list[dict[str, Any]]:
        """``folder``'s entries: each a ``name``, ``path``, ``size``,
        ``modified`` and ``is_folder``."""

    @classmethod
    def services(cls) -> builtins.list[str]:
        return ["cloud_storage"]


class CloudFile(BaseModel):
    """A file in a user's own store, as the routes list it."""

    path: str = Field(..., description="The file's id or path at its provider")
    name: str
    mime_type: str | None = None
    modified_at: str | None = Field(None, description="ISO 8601")
    size: int | None = None
    starred: bool = False
    is_folder: bool = False


class CloudFileContent(CloudFile):
    content: str = Field(..., description="The file as text (a document, exported)")


class AbstractDelegatedCloudProvider:
    """A user's **own** files at a service they signed in to (Google Drive, …),
    reached with their access token from ``oauth_consumer``: never a
    deployment-wide credential, and never another user's files.

    Unlike an ``AbstractCloudProvider`` (the deployment's object store,
    rotated across instances), a delegated provider acts for one requester,
    so it is what the ``/v1/cloud`` routes serve. A subclass registers itself
    by ``name`` and names the identity provider (``oauth_consumer``'s public
    name) and the scope its calls need.
    """

    name: ClassVar[str] = ""
    friendly_name: ClassVar[str] = ""
    identity_provider: ClassVar[str] = ""
    required_scope: ClassVar[str] = ""
    registry: ClassVar[dict[str, type["AbstractDelegatedCloudProvider"]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.name:
            AbstractDelegatedCloudProvider.registry[cls.name] = cls

    @classmethod
    @abstractmethod
    async def list(
        cls, access_token: str, folder: str, search: str | None
    ) -> list[CloudFile]:
        """The readable files in ``folder`` ("" for everywhere), newest first,
        whose name contains ``search`` when it is given."""

    @classmethod
    @abstractmethod
    async def read(cls, access_token: str, path: str) -> CloudFileContent:
        """The file at ``path``, as text."""


class EXT_Cloud(AbstractStaticExtension):
    name: ClassVar[str] = "cloud"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Cloud object storage on S3, Azure Blob, Google Cloud Storage, Dropbox "
        "and Nextcloud"
    )

    _env: ClassVar[dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="oauth_consumer",
                friendly_name="OAuth sign-in",
                optional=True,
                reason="The user's own access token for a delegated provider (Google Drive)",
            )
        ]
    )
    _abilities: ClassVar[set[str]] = AbstractCloudProvider._abilities

    @classmethod
    def withheld_instances(cls, model_registry: Any) -> frozenset[str]:
        """The stores kept for one extension (``cloud.Reserved``)."""
        from zephyrex.extensions.cloud.Reserved import reserved_instances

        return reserved_instances(model_registry)

    @classmethod
    def get_required_permissions(cls) -> list[str]:
        return ["cloud:read", "cloud:write"]

    @classmethod
    @ability("upload_file")
    async def upload_file(
        cls, path: str, content: bytes, provider: str | None = None
    ) -> dict[str, Any]:
        """Store ``content`` at ``path``: on ``provider``, else on the first
        healthy provider of the rotation. The answer names the provider."""
        if len(content) > MAX_UPLOAD_BYTES:
            raise InvalidInputExternalError(
                f"A file may be at most {MAX_UPLOAD_BYTES} bytes"
            )
        normalised = object_path(path)
        stored: dict[str, Any]
        if provider is None:
            stored = await cls.rotate_provider("upload", normalised, content)
        else:
            stored = await cls.rotate_provider_for(
                provider, "upload", normalised, content
            )
        return cast(dict[str, Any], stored)

    @classmethod
    @ability("download_file")
    async def download_file(cls, provider: str, path: str) -> bytes:
        content: bytes = await cls.rotate_provider_for(
            provider, "download", object_path(path)
        )
        return content

    @classmethod
    @ability("delete_file")
    async def delete_file(cls, provider: str, path: str) -> dict[str, Any]:
        normalised = object_path(path)
        await cls.rotate_provider_for(provider, "delete", normalised)
        return {"deleted": True, "path": normalised, "provider": provider}

    @classmethod
    @ability("list_files")
    async def list_files(cls, provider: str, folder: str = "") -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = await cls.rotate_provider_for(
            provider, "list", object_path(folder, folder=True)
        )
        return found

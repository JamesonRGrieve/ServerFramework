# SPDX-License-Identifier: AGPL-3.0-or-later
"""A directory on the server's own disk, as an object store: for a
self-hosted deployment with no object storage, and for development.

The instance's ``directory`` setting (else ``CLOUD_LOCAL_DIRECTORY``) is
the store's root; it is created on first write. Every path is normalised by
``object_path`` and then must still resolve inside the root, so neither
``..`` nor a symlink planted in the store can reach outside it.

The disk is the operator's: only a root- or system-scoped instance may use
it (``operator_scopes_only``). A user or team naming a directory would
otherwise read and write anywhere the server can, and a user- or
team-scoped row made before that is refused where it is used.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.cloud.EXT_Cloud import AbstractCloudProvider
from zephyrex.extensions.cloud.Reserved import RESERVED_FOR
from zephyrex.extensions.ExternalErrors import (
    NotConfiguredExternalError,
    InvalidInputExternalError,
    PermanentExternalError,
)
from zephyrex.logic.BLL_Providers import OPERATOR_SCOPES, ProviderInstanceModel


class PRV_LocalDisk_Cloud(AbstractCloudProvider):
    name: ClassVar[str] = "local_disk"
    friendly_name: ClassVar[str] = "Local disk"
    description: ClassVar[str] = "A directory on the server's own disk"
    # Its instances read and write the server's own disk: no user or team
    # holds one.
    operator_scopes_only: ClassVar[bool] = True
    instance_settings: ClassVar[tuple[InstanceSetting, ...]] = (
        InstanceSetting(
            "directory",
            "The store's root directory on the server",
            env="CLOUD_LOCAL_DIRECTORY",
        ),
        RESERVED_FOR,
    )

    @classmethod
    def _root(cls, instance: ProviderInstanceModel) -> Path:
        if instance.scope not in OPERATOR_SCOPES:
            raise PermanentExternalError(
                "The server's disk is used only by the operator's instances",
                provider=cls.name,
            )
        directory = cls.setting(instance, "directory")
        if not directory:
            raise NotConfiguredExternalError(
                "Local disk directory not configured", provider=cls.name
            )
        return Path(str(directory)).resolve()

    @classmethod
    def _inside(cls, instance: ProviderInstanceModel, path: str) -> Path:
        """``path`` under the root, refused if it resolves anywhere else."""
        root = cls._root(instance)
        target = (root / path).resolve()
        if target != root and root not in target.parents:
            raise InvalidInputExternalError(
                f"{path!r} is outside the store", provider=cls.name
            )
        return target

    @classmethod
    async def upload(
        cls, instance: ProviderInstanceModel, path: str, content: bytes
    ) -> dict[str, Any]:
        target = cls._inside(instance, path)

        def write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f".{target.name}.partial")
            partial.write_bytes(content)
            partial.replace(target)

        await asyncio.to_thread(write)
        return {"path": path, "size": len(content), "provider": cls.name}

    @classmethod
    async def download(cls, instance: ProviderInstanceModel, path: str) -> bytes:
        target = cls._inside(instance, path)
        if not target.is_file():
            raise PermanentExternalError(f"{path!r} not found", provider=cls.name)
        return await asyncio.to_thread(target.read_bytes)

    @classmethod
    async def delete(cls, instance: ProviderInstanceModel, path: str) -> None:
        target = cls._inside(instance, path)
        if not target.is_file():
            raise PermanentExternalError(f"{path!r} not found", provider=cls.name)
        await asyncio.to_thread(target.unlink)

    @classmethod
    async def list(
        cls, instance: ProviderInstanceModel, folder: str
    ) -> list[dict[str, Any]]:
        directory = cls._inside(instance, folder) if folder else cls._root(instance)
        if not directory.is_dir():
            return []
        root = cls._root(instance)
        entries = []
        for child in sorted(directory.iterdir()):
            if child.name.endswith(".partial") or child.is_symlink():
                continue
            stat = child.stat()
            entries.append(
                {
                    "name": child.name,
                    "path": child.relative_to(root).as_posix(),
                    "size": stat.st_size if child.is_file() else None,
                    "modified": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                    "is_folder": child.is_dir(),
                }
            )
        return entries

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Archives of audit rows, in the operator's cloud store, encrypted.

A class whose policy archives has its expired rows stored here before they
are deleted: from then on the archive is their only copy. So nothing counts
as archived until its file was read back and matched, and its record written.

- **Where**: one provider instance of the ``cloud`` extension, named by id
  (``AUDIT_RETENTION_ARCHIVE_INSTANCE_ID``). It is the operator's, and marked
  ``reserved_for`` = ``audit_retention``, so no cloud ability reaches it
  (``cloud.Reserved``). There is no other store to fall back on.
- **How**: gzipped JSON lines, sealed with AES-256-GCM under a key from
  ``AUDIT_RETENTION_ARCHIVE_KEYS``, bound to the file's path. Without a key
  nothing is archived.
- **What is kept of it**: a row of ``audit_retention_archives`` with the path,
  the SHA-256 of the stored bytes, the key's id and the number of rows. Only
  this module writes it; no route or GraphQL type reaches the table.

A failure is told by its kind alone: never a key, a credential or a store's
own words.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from pydantic import Field
from sqlalchemy import select, update

from zephyrex.extensions.audit_retention.EXT_AuditRetention import (
    ARCHIVE_INSTANCE_SETTING,
    ARCHIVE_KEYS_SETTING,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager import (
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
    _cache_sync_run,
)
from zephyrex.logic.RootAccess import db_for, root_id
from zephyrex.pydantic2.registry import BaseModel, ModelRegistry
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

# What the store's ``reserved_for`` must say.
RESERVED_FOR_US = "audit_retention"

# Rows of one file, before compression: well under what a store takes at once.
MAX_BATCH_BYTES = 32 * 1024 * 1024
MAX_LISTED = 200
ACCOUNTS_AT_ONCE = 500
KEY_BYTES = 32
NONCE_BYTES = 12
_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ArchiveRefused(RuntimeError):
    """Nothing was archived. The message is this module's own: safe to keep
    in a report."""


class ArchiveDeleted(ArchiveRefused):
    """The file was deleted; only its record is left."""


class AuditRetentionArchiveModel(
    ApplicationModel, UpdateMixinModel, metaclass=ModelMeta
):
    """One archived file of audit rows: where it is and what it must hash to."""

    class_name: str = Field(..., description="The registration whose rows it holds")
    provider_instance_id: str = Field(..., description="The store it is in")
    path: str = Field(..., description="Its path in that store")
    sha256: str = Field(..., description="The SHA-256 of its stored bytes, in hex")
    size: int = Field(..., description="Its stored length in bytes")
    row_count: int = Field(..., description="How many rows it holds")
    key_id: str = Field(..., description="The id of the key it is encrypted with")
    deletion_started_at: Optional[datetime] = Field(
        None, description="When ROOT had its file deleted"
    )
    # Not deleted_at: privacy purges such rows, and this record stays.
    file_deleted_at: Optional[datetime] = Field(
        None, description="When the store confirmed that its file is deleted"
    )
    file_deleted_by_user_id: Optional[str] = Field(
        None, description="Who had its file deleted"
    )
    deletion_reason: Optional[str] = Field(None, description="Why it was deleted")
    table_comment: ClassVar[str] = (
        "Archived audit rows: each file's place, digest and key id"
    )
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_audit_retention_archives_class_name", columns=("class_name",)
        ),
        # Every cloud call asks which stores hold archives.
        TableIndex(
            name="ix_audit_retention_archives_provider_instance_id",
            columns=("provider_instance_id",),
        ),
    )

    class Create(BaseModel):
        class_name: str
        provider_instance_id: str
        path: str
        sha256: str
        size: int
        row_count: int
        key_id: str

    class Update(BaseModel):
        pass


@dataclass(frozen=True)
class Archive:
    """The record of one archived file."""

    id: str
    class_name: str
    provider_instance_id: str
    path: str
    sha256: str
    size: int
    row_count: int
    key_id: str
    created_at: datetime
    # Set and still listed: whether the file is gone was never confirmed.
    deletion_started_at: Optional[datetime] = None
    file_deleted_at: Optional[datetime] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            name: value.isoformat() if isinstance(value, datetime) else value
            for name, value in asdict(self).items()
        }


class Archives(Protocol):
    """Where the retention service archives."""

    def store(self, class_name: str, rows: Sequence[Dict[str, Any]]) -> Archive:
        """Archive the rows as one file. It returns once they can be read
        back; otherwise it raises, and they must not be deleted."""

    def listed(self, class_name: Optional[str], limit: int) -> List[Archive]:
        """The newest archives first."""

    def verify(self, archive_id: str) -> Optional[bool]:
        """Whether the file is still what was stored; None: no such one."""

    def read(self, archive_id: str) -> Optional[Tuple[Archive, List[Dict[str, Any]]]]:
        """Its record and rows; None: no such one. It raises unless the file
        is still what was stored."""

    def delete(self, archive: Archive, reason: str, by: str) -> None:
        """Delete the file and close its record. It raises when the store
        did not confirm: the record then stays, marked as started."""


def _line(row: Dict[str, Any]) -> bytes:
    return json.dumps(row, sort_keys=True, default=str).encode("utf-8")


def batches(
    rows: Sequence[Dict[str, Any]], max_bytes: int = MAX_BATCH_BYTES
) -> Iterator[List[Dict[str, Any]]]:
    """``rows`` in order, in groups of at most ``max_bytes`` of JSON (a row
    larger than that goes alone)."""
    group: List[Dict[str, Any]] = []
    held = 0
    for row in rows:
        length = len(_line(row)) + 1
        if group and held + length > max_bytes:
            yield group
            group, held = [], 0
        group.append(row)
        held += length
    if group:
        yield group


def archive_keys() -> List[Tuple[str, bytes]]:
    """The deployment's archive keys, ``id:base64`` separated by commas. The
    first one encrypts; the others still read what they encrypted."""
    keys: List[Tuple[str, bytes]] = []
    for entry in (env(ARCHIVE_KEYS_SETTING) or "").split(","):
        if not entry.strip():
            continue
        key_id, _, encoded = entry.strip().partition(":")
        try:
            key = base64.b64decode(encoded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            key = b""
        # Never the entry itself: without its colon it is all key.
        if not _KEY_ID.fullmatch(key_id) or len(key) != KEY_BYTES:
            raise ArchiveRefused(
                f"{ARCHIVE_KEYS_SETTING}: key {len(keys) + 1} is not an id, a colon "
                f"and {KEY_BYTES} bytes in base64"
            )
        if key_id in dict(keys):
            raise ArchiveRefused(f"{ARCHIVE_KEYS_SETTING}: two keys have one id")
        keys.append((key_id, key))
    if not keys:
        raise ArchiveRefused(f"{ARCHIVE_KEYS_SETTING} is not set")
    return keys


def seal(content: bytes, key: bytes, path: str) -> bytes:
    """``content`` encrypted for ``path``: moved to another path, it no
    longer opens."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, content, path.encode("utf-8"))


def unseal(stored: bytes, key: bytes, path: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        content: bytes = AESGCM(key).decrypt(
            stored[:NONCE_BYTES], stored[NONCE_BYTES:], path.encode("utf-8")
        )
    except (InvalidTag, ValueError) as error:
        raise ArchiveRefused("the archive does not open with its key") from error
    return content


def archive_path(class_name: str, now: datetime) -> str:
    """A path nothing else has. The class's name is spelled in plain
    characters; its record has the exact one."""
    plain = re.sub(r"[^A-Za-z0-9_-]", "_", class_name)[:100]
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    return f"audit-retention/{plain}/{stamp}-{uuid.uuid4().hex}.jsonl.gz.enc"


class CloudArchives:
    """Archives in the cloud store the deployment names. ``registry`` finds
    the app's model registry at each use, as ``DatabaseHolds`` does."""

    def __init__(
        self, registry: Callable[[], Optional[Any]] = ModelRegistry.attached
    ) -> None:
        self._find_registry = registry

    @property
    def _registry(self) -> Any:
        registry = self._find_registry()
        if registry is None:
            raise ArchiveRefused("no app is bound to archive with")
        return registry

    def _store(self, instance_id: str) -> Tuple[Any, Any]:
        """The store's provider class and instance, refused unless it is the
        operator's, in use, and kept for these archives alone."""
        from fastapi import HTTPException

        from zephyrex.logic.BLL_Providers import (
            ProviderInstanceManager,
            is_operator_instance,
        )

        registry = self._registry
        if "cloud" not in registry.loaded_extension_names():
            raise ArchiveRefused("the cloud extension is not loaded")
        from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud
        from zephyrex.extensions.cloud.Reserved import RESERVED_KEY

        try:
            instance = ProviderInstanceManager.trusted(registry).get(id=instance_id)
            provider = EXT_Cloud.provider_class_for(instance)
        except (HTTPException, LookupError) as error:
            raise ArchiveRefused("the archive store is no cloud store") from error
        if not is_operator_instance(instance):
            raise ArchiveRefused("the archive store is not the operator's own")
        if instance.enabled is False:
            raise ArchiveRefused("the archive store is disabled")
        if provider.setting(instance, RESERVED_KEY) != RESERVED_FOR_US:
            raise ArchiveRefused(
                f"the archive store's {RESERVED_KEY} is not {RESERVED_FOR_US}"
            )
        return provider, instance

    def _read(self, provider: Any, instance: Any, path: str) -> bytes:
        content: bytes = _cache_sync_run(
            provider.download(instance, path), timeout=None
        )
        return content

    def store(self, class_name: str, rows: Sequence[Dict[str, Any]]) -> Archive:
        from zephyrex.extensions.cloud.EXT_Cloud import MAX_UPLOAD_BYTES

        instance_id = (env(ARCHIVE_INSTANCE_SETTING) or "").strip()
        if not instance_id:
            raise ArchiveRefused(f"{ARCHIVE_INSTANCE_SETTING} is not set")
        key_id, key = archive_keys()[0]
        provider, instance = self._store(instance_id)
        now = datetime.now(timezone.utc)
        path = archive_path(class_name, now)
        sealed = seal(gzip.compress(b"\n".join(map(_line, rows))), key, path)
        if len(sealed) > MAX_UPLOAD_BYTES:
            raise ArchiveRefused("one row is larger than a store takes")
        _cache_sync_run(provider.upload(instance, path, sealed), timeout=None)
        digest = hashlib.sha256(sealed).hexdigest()
        if hashlib.sha256(self._read(provider, instance, path)).hexdigest() != digest:
            raise ArchiveRefused("the store gave back something else")
        archive = Archive(
            id=str(uuid.uuid4()),
            class_name=class_name,
            provider_instance_id=instance_id,
            path=path,
            sha256=digest,
            size=len(sealed),
            row_count=len(rows),
            key_id=key_id,
            created_at=now,
        )
        self._record(archive)
        return archive

    def _record(self, archive: Archive) -> None:
        registry = self._registry
        db = db_for(AuditRetentionArchiveModel, registry)
        session = registry.DB.session()
        try:
            session.add(db(**asdict(archive), created_by_user_id=root_id()))
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    def _records(
        self, *, archive_id: Optional[str], class_name: Optional[str], limit: int
    ) -> List[Archive]:
        registry = self._registry
        db = db_for(AuditRetentionArchiveModel, registry)
        query = select(db).order_by(db.created_at.desc(), db.id).limit(limit)
        if archive_id is not None:
            query = query.where(db.id == archive_id)
        else:
            query = query.where(db.file_deleted_at.is_(None))
        if class_name is not None:
            query = query.where(db.class_name == class_name)
        session = registry.DB.session()
        try:
            return [
                Archive(
                    **{
                        name: getattr(row, name)
                        for name in Archive.__dataclass_fields__
                    }
                )
                for row in session.execute(query).scalars()
            ]
        finally:
            session.close()

    def listed(self, class_name: Optional[str], limit: int) -> List[Archive]:
        return self._records(archive_id=None, class_name=class_name, limit=limit)

    def verify(self, archive_id: str) -> Optional[bool]:
        """Its bytes hash to what was recorded, and open with their key to as
        many rows. A store that can't be asked raises: that is no answer."""
        archive = self._found(archive_id)
        return None if archive is None else self._lines(archive) is not None

    def read(self, archive_id: str) -> Optional[Tuple[Archive, List[Dict[str, Any]]]]:
        archive = self._found(archive_id)
        if archive is None:
            return None
        lines = self._lines(archive)
        if lines is None:
            raise ArchiveRefused("the file is not what was stored")
        return archive, [json.loads(line) for line in lines]

    def delete(self, archive: Archive, reason: str, by: str) -> None:
        """The record is marked before the file goes: a deletion cut short
        shows. A file already missing is not told from a store set up wrong
        (S3 answers 404 to both), so nothing here concludes that it is gone."""
        provider, instance = self._store(archive.provider_instance_id)
        self._mark(
            archive.id,
            deletion_started_at=datetime.now(timezone.utc),
            deletion_reason=reason,
            file_deleted_by_user_id=by,
        )
        _cache_sync_run(provider.delete(instance, archive.path), timeout=None)
        self._mark(archive.id, file_deleted_at=datetime.now(timezone.utc))

    def _mark(self, archive_id: str, **values: Any) -> None:
        registry = self._registry
        db = db_for(AuditRetentionArchiveModel, registry)
        session = registry.DB.session()
        try:
            session.execute(
                update(db)
                .where(db.id == archive_id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    def _found(self, archive_id: str) -> Optional[Archive]:
        found = self._records(archive_id=archive_id, class_name=None, limit=1)
        if found and found[0].file_deleted_at is not None:
            raise ArchiveDeleted("it was deleted")
        return found[0] if found else None

    def _lines(self, archive: Archive) -> Optional[List[bytes]]:
        """The file's rows, still JSON; None when it is not what was stored."""
        key = dict(archive_keys()).get(archive.key_id)
        if key is None:
            raise ArchiveRefused(f"key {archive.key_id} is not configured")
        provider, instance = self._store(archive.provider_instance_id)
        stored = self._read(provider, instance, archive.path)
        if hashlib.sha256(stored).hexdigest() != archive.sha256:
            return None
        lines = gzip.decompress(unseal(stored, key, archive.path)).split(b"\n")
        return lines if len(lines) == archive.row_count else None


def live_accounts(
    ids: FrozenSet[str], registry: Optional[Any] = None
) -> FrozenSet[str]:
    """Those of ``ids`` that are an account not deleted. ``registry``: the
    app's, or the attached one."""
    from zephyrex.logic.BLL_Auth.user import UserModel

    registry = registry if registry is not None else ModelRegistry.attached()
    if registry is None:
        raise RuntimeError("no app is bound to read the accounts from")
    db = db_for(UserModel, registry)
    asked = sorted(ids)
    live: List[str] = []
    session = registry.DB.session()
    try:
        for start in range(0, len(asked), ACCOUNTS_AT_ONCE):
            some = asked[start : start + ACCOUNTS_AT_ONCE]
            query = select(db.id).where(db.id.in_(some), db.deleted_at.is_(None))
            live.extend(str(found) for (found,) in session.execute(query))
    finally:
        session.close()
    return frozenset(live)


def _archive_stores(model_registry: Any) -> FrozenSet[str]:
    """The instances that hold an archive, marked or not. None in an app
    without this extension: it has no table of them, and the slot is the
    whole process's."""
    if RESERVED_FOR_US not in model_registry.loaded_extension_names():
        return frozenset()
    db = db_for(AuditRetentionArchiveModel, model_registry)
    session = model_registry.DB.session()
    try:
        rows = session.execute(
            select(db.provider_instance_id)
            .where(db.file_deleted_at.is_(None))
            .distinct()
        )
        return frozenset(str(instance_id) for (instance_id,) in rows)
    finally:
        session.close()


def _keep_archive_stores_apart() -> None:
    from zephyrex.extensions.cloud.Reserved import archive_stores_slot

    archive_stores_slot.register(_archive_stores)


_keep_archive_stores_apart()


__all__ = [
    "Archive",
    "ArchiveDeleted",
    "ArchiveRefused",
    "Archives",
    "AuditRetentionArchiveModel",
    "CloudArchives",
    "live_accounts",
]

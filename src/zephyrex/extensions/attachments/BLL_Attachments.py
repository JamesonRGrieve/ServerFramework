# SPDX-License-Identifier: AGPL-3.0-or-later
"""Attachments: files stored in the framework's cloud storage and attached to any record.

- ``/v1/asset``: an uploaded file (a picture, a document). It is made only by
  ``POST /v1/asset/upload`` (the raw bytes, its ``Content-Type`` and ``?name=``), stored through
  the ``cloud`` extension's provider rotation, and read back by
  ``GET /v1/asset/{asset_id}/content``. Its uploader reads and deletes it; anyone who can view a
  record it is attached to can read its content too, so a picture shows wherever its record does.
  An upload's bytes must be what its ``Content-Type`` says (415), and one user's uploads hold at
  most ``ATTACHMENTS_USER_QUOTA_BYTES`` together (413; 512 MiB unless the operator sets it, and
  0 or less for no quota). ROOT, SYSTEM and TEMPLATE, the server's own imports and shared art,
  hold no quota. Its content comes back sandboxed: a picture shown in place, anything else (or any
  file, with ``?download=true``) as a download, under its name. A picture gets a small preview,
  ``GET /v1/asset/{asset_id}/preview``, read by whoever may read its content; one uploaded before
  previews, or one Pillow can't read, has none (404), and a client shows the content instead.
  ``POST /v1/asset/upload?encrypted=true`` stores the bytes encrypted under
  ``FRAMEWORK_FERNET_KEY`` (503 without one) and makes no preview. That keeps them from whoever
  gets at the storage alone; the server itself still decrypts for whoever may read the file.
- ``/v1/attachment``: an asset attached to a record by ``target_entity_type`` (the snake-case
  name of the record's model, e.g. ``location`` for ``LocationModel``), ``target_entity_id`` and a
  ``role`` (``primary_image``, ``header_image``, ``document``, ...). Attaching needs one's own
  asset and EDIT on the record. ``GET /v1/attachment/of`` lists a record's attachments to anyone
  who can view the record, each with its file's ``asset`` (name, content_type, size): what its
  content would tell them anyway. The attacher or an editor of the record removes one.

Records are found through the app's own managers, never another extension's internals, and each
check is the record manager's own (``get`` for VIEW, the permission layer's EDIT check).
"""

import hashlib
import re
import uuid
from typing import Any, ClassVar, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel as RouteModel
from pydantic import ConfigDict, Field
from sqlalchemy import func
from starlette.concurrency import run_in_threadpool

from zephyrex.database.StaticPermissions import (
    is_root_id,
    is_server_id,
    is_system_id,
    is_template_id,
)
from zephyrex.extensions.attachments.Previews import PREVIEW_TYPE, make_preview
from zephyrex.lib.ContentNegotiation import skip_negotiation
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import keep_off_loop
from zephyrex.lib.RecordTarget import can_edit as _can_edit
from zephyrex.lib.RecordTarget import can_view as _can_view
from zephyrex.lib.RequestBody import capped_body
from zephyrex.lib.SecretEncryption import (
    MissingFernetKeyError,
    decrypt_bytes,
    encrypt_bytes,
)
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin, RouteType
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

# The largest file accepted: a picture or a short document.
MAX_ASSET_BYTES = 10 * 1024 * 1024
# What may be uploaded: pictures and PDFs. Anything else is refused (415).
ALLOWED_CONTENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf"}
)
MAX_NAME = 200
# The most one user's uploads may hold, all together: the operator's
# ATTACHMENTS_USER_QUOTA_BYTES (EXT_Attachments._env), else this; 0 or less
# is no quota.
USER_QUOTA_SETTING = "ATTACHMENTS_USER_QUOTA_BYTES"
DEFAULT_USER_QUOTA_BYTES = 512 * 1024 * 1024


def user_quota_bytes() -> Optional[int]:
    """The per-user quota in bytes, or None for none (a setting of 0 or
    less)."""
    setting = str(env(USER_QUOTA_SETTING) or "").strip()
    quota = int(setting) if setting else DEFAULT_USER_QUOTA_BYTES
    return quota if quota > 0 else None


def quota_exempt(user_id: str) -> bool:
    """ROOT, SYSTEM and TEMPLATE hold no per-user quota: one total for the
    server's own imports (a consumer's vault, many megabytes a map) and the
    shared art system_adopt re-owns to TEMPLATE would otherwise refuse them
    all once it passed one user's figure. The type check and sandboxed
    serving still apply to them."""
    return is_server_id(user_id) or is_template_id(user_id)


# How each allowed type's bytes begin: an upload's bytes must be what its
# Content-Type says, so a page or script cannot be stored as a "picture".
SIGNATURES: Dict[str, Tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "application/pdf": (b"%PDF-",),
}
# Shown in the page that asked for them; anything else (a PDF) is a download.
INLINE_CONTENT_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

# A file goes up as its own bytes and comes back as them: content negotiation (JSON, YAML, ...)
# would refuse an image body (415) and a browser's `Accept: image/*` (406).
skip_negotiation(r"/v1/asset/upload")
skip_negotiation(r"/v1/asset/[^/]+/content")
skip_negotiation(r"/v1/asset/[^/]+/preview")


def is_what_it_claims(content_type: str, content: bytes) -> bool:
    """Whether ``content`` begins as ``content_type``'s files do."""
    if content_type == "image/webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return content.startswith(SIGNATURES.get(content_type, (b"\x00\xff",)))


async def _encrypted(content: bytes) -> bytes:
    try:
        return await run_in_threadpool(encrypt_bytes, content)
    except MissingFernetKeyError as error:
        raise HTTPException(
            status_code=503, detail="This server can't encrypt files"
        ) from error


async def _decrypted(content: bytes) -> bytes:
    try:
        return await run_in_threadpool(decrypt_bytes, content)
    except RuntimeError as error:
        # No key, or not the one it was stored with.
        logger.error("An encrypted file can't be read: %s", error)
        raise HTTPException(
            status_code=503, detail="This file can't be decrypted now"
        ) from error


def _file_response(
    content: bytes, content_type: str, disposition: str, cache: str
) -> Response:
    return Response(
        content=content,
        media_type=content_type,
        headers={
            "Cache-Control": cache,
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": disposition,
            # Whatever a file holds, it runs nothing in this origin.
            "Content-Security-Policy": "sandbox",
        },
    )


def content_disposition(content_type: str, name: str, download: bool = False) -> str:
    """How a browser is to take a file: a picture shown in place, anything
    else (or a picture asked for with ``download``) downloaded; under its
    name (RFC 6266, with an ASCII stand-in for a client that reads only
    ``filename``)."""
    shown = content_type in INLINE_CONTENT_TYPES and not download
    kind = "inline" if shown else "attachment"
    plain = "".join(
        c if c.isascii() and (c.isalnum() or c in " ._-()") else "_" for c in name
    )
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


class AssetModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    name: str = Field(..., description="The file's name")
    content_type: str = Field(..., description="Its media type")
    size: int = Field(..., description="Its length in bytes")
    sha256: str = Field(..., description="The SHA-256 of its stored bytes, in hex")
    provider: str = Field(..., description="The cloud provider holding it")
    path: str = Field(..., description="Its path in that provider's store")
    encrypted: bool = Field(False, description="Whether its stored bytes are encrypted")
    preview_path: Optional[str] = Field(
        None, description="The path of its preview in the same store, if it has one"
    )

    table_comment: ClassVar[str] = "Uploaded files, stored in cloud storage"
    # An uploader's own live assets: the upload quota sums them
    # (``stored_bytes``) and an uploader's reads are scoped to them. Its
    # migration (002_attachments_assets_uploader) builds it CONCURRENTLY.
    table_indexes: ClassVar[Tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_assets_created_by_live",
            columns=("created_by_user_id",),
            where="deleted_at IS NULL",
        ),
    )

    class Create(BaseModel):
        # Set by the server: an asset is made only by the upload route.
        name: str
        content_type: str
        size: int
        sha256: str
        provider: str
        path: str
        encrypted: bool = False
        preview_path: Optional[str] = None

    class Update(BaseModel):
        pass

    class Search(ApplicationModel.Search):
        name: Optional[StringSearchModel] = None


class AssetUploaded(RouteModel):
    asset: AssetModel


class AssetManager(AbstractBLLManager, RouterMixin):
    _model = AssetModel

    prefix: ClassVar[Optional[str]] = "/v1/asset"
    tags: ClassVar[Optional[List[str]]] = ["Attachments"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.DELETE,
    ]

    @custom_route(
        method="POST",
        path="/upload",
        output_model=AssetUploaded,
        authentication_type="jwt",
        raw_body=True,
        max_body_bytes=MAX_ASSET_BYTES,
        status_code=201,
        openapi_tags=("Attachments",),
        summary="Upload a file (its raw bytes, its Content-Type, and ?name=; "
        "?encrypted=true stores it encrypted, without a preview)",
        expose_in=(ExposeIn.REST,),
    )
    async def upload_route(
        self, request: Request, name: str = "", encrypted: bool = False
    ) -> AssetUploaded:
        content_type = (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
        )
        if content_type not in ALLOWED_CONTENT_TYPES:
            raise HTTPException(status_code=415, detail="Upload a picture or a PDF")
        cleaned = (name or "").strip()
        if not cleaned or len(cleaned) > MAX_NAME:
            raise HTTPException(
                status_code=422,
                detail=f"A name of 1 to {MAX_NAME} characters is required",
            )
        content = await capped_body(
            request, MAX_ASSET_BYTES, f"A file may be at most {MAX_ASSET_BYTES} bytes"
        )
        if not content:
            raise HTTPException(status_code=422, detail="The file is empty")
        if not is_what_it_claims(content_type, content):
            raise HTTPException(
                status_code=415, detail=f"The file is not a {content_type} file"
            )
        quota = user_quota_bytes()
        if (
            quota is not None
            and not quota_exempt(str(self.requester.id))
            and await run_in_threadpool(self.stored_bytes) + len(content) > quota
        ):
            raise HTTPException(
                status_code=413,
                detail=f"Your files may hold at most {quota} bytes "
                "together; delete one to upload another",
            )
        from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud

        path = f"attachments/{self.requester.id}/{uuid.uuid4().hex}"
        kept, preview = content, None
        if encrypted:
            # A preview would show what the encryption hides.
            kept = await _encrypted(content)
        else:
            preview = await run_in_threadpool(make_preview, content_type, content)
        stored = await EXT_Cloud.upload_file(path=path, content=kept)
        preview_path = None
        if preview is not None:
            # In the same store: the asset names one provider for both.
            beside = f"{path}-preview"
            try:
                shown = await EXT_Cloud.upload_file(
                    path=beside, content=preview, provider=str(stored["provider"])
                )
                preview_path = str(shown.get("path", beside))
            except Exception as error:  # noqa: BLE001 - the file itself is stored
                logger.warning(
                    "No preview stored for an upload: %s: %s",
                    type(error).__name__,
                    error,
                )
        # The file is stored: its record is kept even for a client that left.
        asset = await keep_off_loop(
            self._record_upload,
            kept,
            encrypted=encrypted,
            preview_path=preview_path,
            name=cleaned,
            content_type=content_type,
            size=len(content),
            provider=str(stored["provider"]),
            path=str(stored.get("path", path)),
        )
        return AssetUploaded(asset=asset)

    def _record_upload(self, kept: bytes, **fields: Any) -> AssetModel:
        """The asset of a stored file. Of an encrypted file, the hash is of
        what it encrypts to (``kept``): its own would tell whoever reads the
        database which known file it is."""
        asset: AssetModel = self.create(
            sha256=hashlib.sha256(kept).hexdigest(), **fields
        )
        return asset

    def stored_bytes(self) -> int:
        """How many bytes the requester's own uploads hold now, summed by the
        database: an upload reads one number, not every file its uploader
        has (which it did, row by row, on each upload under the quota)."""
        with self.model_registry.DB.manager._get_db_session() as session:
            total = (
                session.query(func.coalesce(func.sum(self.DB.size), 0))
                .filter(
                    self.DB.created_by_user_id == str(self.requester.id),
                    self.DB.deleted_at.is_(None),
                )
                .scalar()
            )
        return int(total or 0)

    def readable(self, asset_id: str) -> AssetModel:
        """The asset, if the requester uploaded it or can view a record it is attached to;
        otherwise the same 404 as for one that doesn't exist."""
        root = AssetManager.as_system(self.model_registry)
        try:
            asset: AssetModel = self.get(id=asset_id)
            return asset
        except HTTPException as error:
            if error.status_code not in (403, 404):
                raise
        links = AttachmentManager.as_system(self.model_registry).list(asset_id=asset_id)
        for link in links:
            if _can_view(
                self.model_registry,
                str(self.requester.id),
                link.target_entity_type,
                link.target_entity_id,
            ):
                found: AssetModel = root.get(id=asset_id)
                return found
        raise HTTPException(status_code=404, detail="Asset not found")

    @custom_route(
        method="GET",
        path="/{asset_id}/content",
        authentication_type="jwt",
        response_class=Response,
        openapi_tags=("Attachments",),
        summary="The file's bytes, to its uploader or anyone who can view a record it is attached to",
        expose_in=(ExposeIn.REST,),
    )
    async def content_route(self, asset_id: str, download: bool = False) -> Response:
        """``?download=true``: a picture too is saved, not shown."""
        asset = await run_in_threadpool(self.readable, asset_id)
        from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud

        content = await EXT_Cloud.download_file(asset.provider, asset.path)
        if asset.encrypted:
            content = await _decrypted(content)
        return _file_response(
            content,
            asset.content_type,
            content_disposition(asset.content_type, asset.name, download),
            # A browser's cache would keep a plain copy of an encrypted file.
            "private, no-store" if asset.encrypted else "private, max-age=3600",
        )

    @custom_route(
        method="GET",
        path="/{asset_id}/preview",
        authentication_type="jwt",
        response_class=Response,
        openapi_tags=("Attachments",),
        summary="A small WebP of a picture, to whoever may read its content; "
        "404 for a file without one",
        expose_in=(ExposeIn.REST,),
    )
    async def preview_route(self, asset_id: str) -> Response:
        asset = await run_in_threadpool(self.readable, asset_id)
        if not asset.preview_path:
            raise HTTPException(status_code=404, detail="This file has no preview")
        from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud

        return _file_response(
            await EXT_Cloud.download_file(asset.provider, asset.preview_path),
            PREVIEW_TYPE,
            "inline",
            "private, max-age=3600",
        )

    def delete(self, id: str) -> None:
        """The uploader deletes an asset; its attachments go with it."""
        asset = self.get(id=id)
        root = AttachmentManager.as_system(self.model_registry)
        for link in root.list(asset_id=asset.id):
            root.delete_row(link.id)
        super().delete(id)


class AttachmentModel(
    ApplicationModel, UpdateMixinModel, AssetModel.Reference, metaclass=ModelMeta
):
    target_entity_type: str = Field(
        ..., description="The record's type: its model's snake-case name"
    )
    target_entity_id: str = Field(..., description="The record's id")
    role: str = Field(
        ...,
        description="What the asset is to the record (primary_image, document, ...)",
    )

    table_comment: ClassVar[str] = "Assets attached to records by type and id"

    class Create(BaseModel, AssetModel.Reference.ID):
        target_entity_type: str
        target_entity_id: str
        role: str = "primary_image"

    class Update(BaseModel):
        pass

    class Search(ApplicationModel.Search, AssetModel.Reference.ID.Search):
        target_entity_type: Optional[StringSearchModel] = None
        target_entity_id: Optional[StringSearchModel] = None
        role: Optional[StringSearchModel] = None


class AssetSummary(RouteModel):
    """What a record's viewer may know of an attached file: as much as its content tells them."""

    name: str
    content_type: str
    size: int
    encrypted: bool
    has_preview: bool


class AttachmentOf(RouteModel):
    """An attachment as ``/v1/attachment/of`` lists it: the row, and its file's name, type and size."""

    model_config = ConfigDict(extra="allow")

    id: str
    asset_id: str
    target_entity_type: str
    target_entity_id: str
    role: str
    asset: AssetSummary


class AttachmentList(RouteModel):
    attachments: List[AttachmentOf]


class AttachmentManager(AbstractBLLManager, RouterMixin):
    _model = AttachmentModel

    prefix: ClassVar[Optional[str]] = "/v1/attachment"
    tags: ClassVar[Optional[List[str]]] = ["Attachments"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.CREATE,
        RouteType.GET,
        RouteType.DELETE,
    ]

    def create(self, **kwargs: Any) -> Any:
        """One's own asset attached to a record one may edit; with
        ``entities=[...]``, several, each checked so before any is written."""
        entities = kwargs.pop("entities", None)
        if entities is not None:
            if not isinstance(entities, list) or not entities:
                raise HTTPException(
                    status_code=422, detail="entities is a non-empty list"
                )
            checked = [self._checked({**kwargs, **dict(e)}) for e in entities]
            return super().create(entities=checked)
        return super().create(**self._checked(kwargs))

    def _checked(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """One attachment's fields once its asset is the requester's own and
        its record one they may edit (404 otherwise, alike for missing)."""
        if not kwargs.get("asset_id"):
            raise HTTPException(status_code=422, detail="An attachment names its asset")
        role = str(kwargs.get("role") or "primary_image")
        if not ROLE_PATTERN.match(role):
            raise HTTPException(
                status_code=422, detail="role is a short snake_case name"
            )
        requester = str(self.requester.id)
        # Someone else's asset reads as missing.
        AssetManager(requester_id=requester, model_registry=self.model_registry).get(
            id=kwargs["asset_id"]
        )
        target_type, target_id = (
            kwargs["target_entity_type"],
            kwargs["target_entity_id"],
        )
        if not server_side(requester) and not _can_edit(
            self.model_registry, requester, target_type, target_id
        ):
            # The same 404 whether the record is missing or merely not the requester's to change.
            raise HTTPException(status_code=404, detail="Record not found")
        return {
            "target_entity_type": target_type,
            "target_entity_id": target_id,
            "asset_id": kwargs["asset_id"],
            "role": role,
        }

    @custom_route(
        method="GET",
        path="/of",
        output_model=AttachmentList,
        authentication_type="jwt",
        openapi_tags=("Attachments",),
        summary="A record's attachments with each file's name, type and size, to anyone who can view the record (optionally one role)",
        expose_in=(ExposeIn.REST,),
    )
    def of_route(
        self, target_entity_type: str, target_entity_id: str, role: str = ""
    ) -> AttachmentList:
        if not _can_view(
            self.model_registry,
            str(self.requester.id),
            target_entity_type,
            target_entity_id,
        ):
            raise HTTPException(status_code=404, detail="Record not found")
        filters: Dict[str, Any] = {
            "target_entity_type": target_entity_type,
            "target_entity_id": target_entity_id,
        }
        if role:
            filters["role"] = role
        rows = AttachmentManager.as_system(self.model_registry).list(**filters)
        # Read as SYSTEM once the record's VIEW check has passed: a viewer may read each file's
        # content, so its name, type and size too. Only rows whose file is still there: a deleted
        # asset's attachments never show. Every file in one read, not one per attachment.
        assets = AssetManager.as_system(self.model_registry)
        asset_ids = sorted({str(row.asset_id) for row in rows})
        found: Dict[str, AssetModel] = {
            str(asset.id): asset
            for asset in (
                assets.list(filters=[assets.DB.id.in_(asset_ids)]) if asset_ids else []
            )
        }
        listed: List[AttachmentOf] = []
        for row in sorted(rows, key=lambda row: str(row.created_at)):
            asset = found.get(str(row.asset_id))
            if asset is None:
                continue
            summary = AssetSummary(
                name=asset.name,
                content_type=asset.content_type,
                size=asset.size,
                encrypted=asset.encrypted,
                has_preview=bool(asset.preview_path),
            )
            # The row's own ``asset`` (its reference) gives way to what a viewer may know of it.
            listed.append(
                AttachmentOf(**row.model_dump(exclude={"asset"}), asset=summary)
            )
        return AttachmentList(attachments=listed)

    def delete(self, id: str) -> None:
        """The attacher, or anyone who may edit the record, removes an attachment."""
        root = AttachmentManager.as_system(self.model_registry)
        link = root.get(id=id)
        requester = str(self.requester.id)
        mine = str(getattr(link, "created_by_user_id", "")) == requester
        if not (
            server_side(requester)
            or mine
            or _can_edit(
                self.model_registry,
                requester,
                link.target_entity_type,
                link.target_entity_id,
            )
        ):
            raise HTTPException(status_code=404, detail="Attachment not found")
        root.delete_row(id)

    def delete_row(self, id: str) -> None:
        """Delete the attachment row itself, once removal is authorized."""
        super().delete(id)

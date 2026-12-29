# SPDX-License-Identifier: AGPL-3.0-or-later
"""The queue of model downloads (AGInYourPC #23): a request to download a
model's files answers at once (202) with a row, and the row tells how the
download is going.

- ``POST /v1/model_download/queue``: queue the files of a model the caller
  may use, with a ``priority`` (higher first; the older of two equal ones).
  Asking again while the caller's own request is open answers with that one,
  its priority raised to the higher of the two.
- ``GET /v1/model_download/{id}``, and the list and search routes: ``state``
  is ``queued``, ``running``, ``done`` or ``failed``; ``done`` and ``total``
  count files, ``step`` names the one being fetched.

``start_due`` (run by ``SVC_ModelDownloads``) starts what is due, at most
``LOCAL_AI_MAX_DOWNLOADS`` at a time over the whole server and never two of
one model. A second user's request for a model already being downloaded waits
for it, then finds the files there. Each download is a ``BackgroundJob``: one
whose worker died goes back into the queue, and files already verified are
not fetched again."""

import asyncio
from datetime import datetime, timezone
from functools import partial
from typing import Any, ClassVar, Dict, List, Optional, Type

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.extensions.ai.UsableInstances import usable_instance
from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.local_ai.LocalAI import AbstractLocalAIProvider
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import (
    OWNERSHIP_FIELDS,
    each_created,
    owned_by,
    without,
)
from zephyrex.logic.BackgroundJob import (
    RUNNING,
    BackgroundJobMixinModel,
    JobError,
    JobHandle,
    JobStore,
    check_stale,
    start_job,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import live_row
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel

QUEUED = "queued"
DEFAULT_MAX_DOWNLOADS = 1
MAX_PRIORITY = 100


class ModelDownloadModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    BackgroundJobMixinModel.Optional,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["ModelDownloadManager"]]
    provider_instance_id: str = Field(..., description="The model downloaded")
    priority: int = Field(0, description="Higher is downloaded first")

    table_comment: ClassVar[str] = "Downloads of local models' files, a queue"

    class Create(BaseModel):
        user_id: Optional[str] = None
        provider_instance_id: str
        priority: int = 0
        state: Optional[str] = QUEUED

    class Update(BaseModel):
        priority: Optional[int] = None
        state: Optional[str] = None
        done: Optional[int] = None
        total: Optional[int] = None
        step: Optional[str] = None
        result: Optional[Dict[str, Any]] = None
        error: Optional[str] = None
        heartbeat_at: Optional[datetime] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        provider_instance_id: Optional[StringSearchModel] = None
        state: Optional[StringSearchModel] = None


class QueueModelDownload(RouteModel):
    provider_instance_id: str = Field(..., description="The model to download")
    priority: int = Field(
        0,
        ge=-MAX_PRIORITY,
        le=MAX_PRIORITY,
        description="Higher is downloaded first",
    )


class ModelDownloadManager(AbstractBLLManager, RouterMixin):
    _model = ModelDownloadModel
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.SEARCH,
    ]

    def create(self, **kwargs: Any) -> Any:
        """Downloads are the requester's; ROOT and SYSTEM may name the owner."""
        return super().create(**each_created(kwargs, owned_by(self.requester.id)))

    def update(self, id: str, **kwargs: Any) -> Any:
        """An update never moves a download to another owner or team."""
        return super().update(id, **without(kwargs, OWNERSHIP_FIELDS))

    def queue(self, provider_instance_id: str, priority: int = 0) -> Any:
        """Queue a model's files, or answer with the requester's own request
        for them that is still open."""
        _local_model(self.model_registry, self.requester.id, provider_instance_id)
        row = live_row(
            ModelDownloadModel,
            self.model_registry,
            where=lambda db: [
                db.user_id == self.requester.id,
                db.provider_instance_id == provider_instance_id,
                db.state.in_((QUEUED, RUNNING)),
            ],
        )
        if row is not None:
            if row.state == QUEUED and priority > row.priority:
                return ModelDownloadManager.trusted(self.model_registry).update(
                    id=row.id, priority=priority
                )
            return row
        return self.create(
            provider_instance_id=provider_instance_id,
            priority=priority,
            state=QUEUED,
        )

    @custom_route(
        method="POST",
        path="/queue",
        input_model=QueueModelDownload,
        output_model=ModelDownloadModel,
        status_code=202,
        authentication_type="jwt",
        openapi_tags=("Local AI",),
        summary="Queue the download of a local model's files",
        expose_in=(ExposeIn.REST,),
    )
    async def queue_route(self, body: QueueModelDownload) -> Any:
        try:
            return await call_off_loop(
                self.queue, body.provider_instance_id, body.priority
            )
        except BaseExternalError as exc:
            # The model's own settings: nothing outside the server is asked.
            raise HTTPException(status_code=400, detail=exc.message) from exc


ModelDownloadModel.Manager = ModelDownloadManager


def _local_model(model_registry: Any, requester_id: str, instance_id: str) -> Any:
    """The provider and instance of a local model ``requester_id`` may use
    (404 or 403 otherwise), its files properly declared."""
    provider, instance = usable_instance(
        model_registry,
        requester_id,
        instance_id,
        spend=True,
        providers=_local_providers(model_registry),
    )
    provider.spec(instance)
    return provider, instance


def _local_providers(model_registry: Any) -> List[Type[AbstractLocalAIProvider]]:
    """The model formats of the extensions this app loaded."""
    return [
        provider
        for extension in model_registry.extension_registry.extensions
        for provider in extension.providers
        if issubclass(provider, AbstractLocalAIProvider)
    ]


def max_downloads() -> int:
    raw = env("LOCAL_AI_MAX_DOWNLOADS")
    return max(1, int(raw)) if raw.isdigit() else DEFAULT_MAX_DOWNLOADS


def _store(model_registry: Any, download_id: Any) -> JobStore:
    return JobStore.for_manager(
        lambda: ModelDownloadManager.trusted(model_registry), download_id
    )


def _requeue(store: JobStore, row: Any) -> str:
    """``check_stale``'s undo of a dead download: ``row`` waits again."""
    del row
    store.write({"state": QUEUED, "error": None, "step": None, "done": None})
    return ""


def start_due(model_registry: Any, loop: asyncio.AbstractEventLoop) -> List[str]:
    """Start the queued downloads there is room for, on ``loop``; their ids.
    A running one whose worker died is queued again first."""
    downloads = ModelDownloadManager.trusted(model_registry)
    busy = set()
    for row in downloads.list(state=RUNNING):
        store = _store(model_registry, row.id)
        if not check_stale(row, store, partial(_requeue, store)):
            busy.add(row.provider_instance_id)
    waiting = sorted(
        downloads.list(state=QUEUED), key=lambda row: (-row.priority, row.created_at)
    )
    started = []
    for row in waiting:
        if len(busy) >= max_downloads():
            break
        if row.provider_instance_id in busy:
            continue
        store = _store(model_registry, row.id)
        # Conditional: another worker, or a raised priority, may be ahead.
        now = datetime.now(timezone.utc)
        if not store.write_if(row, {"state": RUNNING, "heartbeat_at": now}):
            continue
        busy.add(row.provider_instance_id)
        start_job(row.id, _download(model_registry, row, loop), store)
        started.append(str(row.id))
    return started


def _download(model_registry: Any, row: Any, loop: asyncio.AbstractEventLoop) -> Any:
    """The work of one download. The files are fetched on the app's event
    loop, whose HTTP client they share; the job's thread waits."""

    def work(job: JobHandle) -> Dict[str, Any]:
        try:
            # Asked again: access may have ended while it was queued.
            provider, instance = _local_model(
                model_registry, row.user_id, row.provider_instance_id
            )
            total = len(provider.spec(instance).files)

            def fetching(done: int, path: str) -> None:
                job.report(step=path, done=done, total=total)

            asyncio.run_coroutine_threadsafe(
                provider.ensure_files(instance, fetching), loop
            ).result()
        except HTTPException as exc:
            raise JobError(str(exc.detail)) from exc
        except BaseExternalError as exc:
            raise JobError(exc.message) from exc
        job.report(done=total)
        return {"files": total}

    return work

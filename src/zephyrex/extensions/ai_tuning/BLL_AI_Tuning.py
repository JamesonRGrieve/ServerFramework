# SPDX-License-Identifier: AGPL-3.0-or-later
"""The local record of each fine-tuning job.

A job belongs to the user who made it: its owner is the requester
whatever the caller names (ROOT and SYSTEM may name another), and an
update never moves it. The provider is the source of truth for a job;
the row mirrors the provider's answer each time the job is made,
refreshed or cancelled. Over REST the table is read-only (get, list,
search), with routes that act on the provider:

- ``POST /v1/tuning_job/submit``: check and upload the dataset(s) to an
  account the caller may spend, start a job, and record it;
- ``POST /v1/tuning_job/{job_id}/refresh`` and ``/cancel``, for a caller
  who may edit the job;
- ``GET /v1/tuning_job/{job_id}/events`` and ``/checkpoints``;
- ``GET /v1/tuning_job/account/{provider_instance_id}/jobs``: the
  account's jobs as the provider lists them, for a caller who may spend it.

Seeing an account is not leave to spend it: submitting a job on it, or
listing every job on it, takes edit or execute (use) access to the
provider instance. Seeing a job is not leave to change it: a refresh or
cancel takes edit access to the job, checked before the provider is
called.
"""

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import (
    Any,
    ClassVar,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
    Type,
)

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.database.StaticPermissions import PermissionType, user_has_permission
from zephyrex.extensions.ai_tuning.TuningProvider import (
    AbstractTuningProvider,
    checked_dataset,
    checked_hyperparameters,
    checked_limit,
    checked_model,
    checked_seed,
    checked_suffix,
)
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    BaseExternalError,
    InvalidInputExternalError,
    RateLimitExternalError,
)
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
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
    server_side,
    without,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
)
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel

logger = logging.getLogger(__name__)

READ_ONLY = [RouteType.GET, RouteType.LIST, RouteType.SEARCH]
TAGS = ("AI Tuning",)
# What a refresh or cancel copies from the provider's answer.
MIRRORED = (
    "status",
    "fine_tuned_model",
    "error",
    "trained_tokens",
    "hyperparameters",
    "finished_at",
)


class _Submission(NamedTuple):
    """What submit checked, off the loop, before it calls the provider."""

    provider: Type[AbstractTuningProvider]
    instance: ProviderInstanceModel
    model: str
    suffix: Optional[str]
    hyperparameters: Dict[str, Any]
    seed: Optional[int]
    training: bytes
    validation: Optional[bytes]


class TuningJobModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["TuningJobManager"]]
    provider: str = Field(..., description="The provider (openai_fine_tuning, …)")
    provider_instance_id: str = Field(..., description="The account it runs on")
    provider_job_id: str = Field(..., description="The provider's job id")
    base_model: str = Field(..., description="The model tuned")
    training_file_id: Optional[str] = Field(None, description="The training file")
    validation_file_id: Optional[str] = Field(None, description="The validation file")
    suffix: Optional[str] = Field(None, description="Added to the tuned model's name")
    status: str = Field(..., description="The provider's status for the job")
    fine_tuned_model: Optional[str] = Field(
        None, description="The tuned model's name, once the job succeeds"
    )
    error: Optional[str] = Field(None, description="Why the job failed")
    trained_tokens: Optional[int] = Field(None, description="Billable tokens trained")
    hyperparameters: Optional[Dict[str, Any]] = Field(
        None, description="The hyperparameters the job used"
    )
    finished_at: Optional[datetime] = Field(None, description="When the job finished")
    refreshed_at: datetime = Field(..., description="When the provider was last read")

    table_comment: ClassVar[str] = (
        "Fine-tuning jobs (a local mirror of each provider's job)"
    )

    class Create(BaseModel):
        user_id: Optional[str] = None
        provider: str
        provider_instance_id: str
        provider_job_id: str
        base_model: str
        training_file_id: Optional[str] = None
        validation_file_id: Optional[str] = None
        suffix: Optional[str] = None
        status: str
        fine_tuned_model: Optional[str] = None
        error: Optional[str] = None
        trained_tokens: Optional[int] = None
        hyperparameters: Optional[Dict[str, Any]] = None
        finished_at: Optional[datetime] = None
        refreshed_at: datetime

    class Update(BaseModel):
        status: Optional[str] = None
        fine_tuned_model: Optional[str] = None
        error: Optional[str] = None
        trained_tokens: Optional[int] = None
        hyperparameters: Optional[Dict[str, Any]] = None
        finished_at: Optional[datetime] = None
        refreshed_at: Optional[datetime] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        provider_instance_id: Optional[StringSearchModel] = None
        provider_job_id: Optional[StringSearchModel] = None
        base_model: Optional[StringSearchModel] = None
        status: Optional[StringSearchModel] = None
        fine_tuned_model: Optional[StringSearchModel] = None


class SubmitTuningJob(RouteModel):
    provider_instance_id: str = Field(..., description="The account to train on")
    base_model: str = Field(..., description="The model to tune")
    training_data: str = Field(..., description="Chat-format JSONL, one example a line")
    validation_data: Optional[str] = Field(None, description="Chat-format JSONL")
    suffix: Optional[str] = Field(None, description="Added to the tuned model's name")
    n_epochs: Optional[int] = Field(None, description="Epochs (provider's choice)")
    batch_size: Optional[int] = Field(None, description="Batch size")
    learning_rate_multiplier: Optional[float] = Field(
        None, description="Learning-rate multiplier"
    )
    seed: Optional[int] = Field(None, description="For a reproducible job")


class JobAction(RouteModel):
    """A refresh or cancel carries nothing but the job in its path."""


class ProviderJob(RouteModel):
    provider_job_id: str
    base_model: str
    status: str
    fine_tuned_model: Optional[str] = None
    training_file_id: Optional[str] = None
    validation_file_id: Optional[str] = None
    error: Optional[str] = None
    trained_tokens: Optional[int] = None
    hyperparameters: Optional[Dict[str, Any]] = None
    finished_at: Optional[datetime] = None


class ProviderJobsPage(RouteModel):
    data: List[ProviderJob]
    has_more: bool


class JobEvent(RouteModel):
    id: Optional[str] = None
    created_at: Optional[str] = None
    level: Optional[str] = None
    message: Optional[str] = None
    type: Optional[str] = None
    data: Optional[Any] = None


class JobEventsPage(RouteModel):
    data: List[JobEvent]
    has_more: bool


class JobCheckpoint(RouteModel):
    id: Optional[str] = None
    created_at: Optional[str] = None
    model: Optional[str] = Field(None, description="Usable as a model name")
    step: Optional[int] = None
    metrics: Dict[str, Any] = Field(default_factory=dict)


class JobCheckpointsPage(RouteModel):
    data: List[JobCheckpoint]
    has_more: bool


@contextmanager
def provider_answers() -> Iterator[None]:
    """A provider's typed failure as the HTTP answer a route gives."""
    try:
        yield
    except InvalidInputExternalError as exc:
        status = 404 if exc.upstream_status == 404 else 400
        raise HTTPException(status_code=status, detail=exc.message) from exc
    except RateLimitExternalError as exc:
        raise HTTPException(
            status_code=429, detail="The provider is limiting this account's requests"
        ) from exc
    except AuthExternalError as exc:
        raise HTTPException(
            status_code=502, detail="The provider refused this account's API key"
        ) from exc
    except BaseExternalError as exc:
        logger.warning("A fine-tuning provider failed: %s", exc)
        raise HTTPException(
            status_code=502, detail="The provider could not be reached or failed"
        ) from exc


class TuningJobManager(AbstractBLLManager, RouterMixin):
    _model = TuningJobModel
    routes_to_register: ClassVar[Optional[List[RouteType]]] = READ_ONLY

    def create(self, **kwargs: Any) -> Any:
        """Jobs are the requester's; ROOT and SYSTEM may name the owner."""
        return super().create(**each_created(kwargs, owned_by(self.requester.id)))

    def update(self, id: str, **kwargs: Any) -> Any:
        """An update never moves a job to another owner or team."""
        return super().update(id, **without(kwargs, OWNERSHIP_FIELDS))

    def _holds(self, record_cls: Any, record_id: str, *levels: PermissionType) -> bool:
        """Whether the requester holds any of ``levels`` on the record."""
        if server_side(self.requester.id):
            return True
        base = self.model_registry.DB.manager.Base
        session = self.model_registry.DB.session()
        try:
            return any(
                user_has_permission(
                    self.requester.id,
                    record_cls.DB(base),
                    record_id,
                    session,
                    level,
                    declarative_base=base,
                )
                for level in levels
            )
        finally:
            session.close()

    def editable(self, job_id: str) -> Any:
        """The job ``job_id`` (404 when the requester cannot see it), once
        the requester may edit it (403 otherwise)."""
        record = self.get(id=job_id)
        if not self._holds(TuningJobModel, job_id, PermissionType.EDIT):
            raise HTTPException(
                status_code=403, detail="Not authorized to change this job"
            )
        return record

    def account(
        self, provider_instance_id: str, spend: bool = False
    ) -> Tuple[Type[AbstractTuningProvider], ProviderInstanceModel]:
        """The fine-tuning provider and instance for an account the
        requester can see (404 for one they cannot). With ``spend``, the
        requester must also hold edit or execute (use) access to it (403
        otherwise): seeing an account is not leave to run jobs on it."""
        ProviderInstanceManager(
            model_registry=self.model_registry, requester_id=self.requester.id
        ).get(id=provider_instance_id)
        if spend and not self._holds(
            ProviderInstanceModel,
            provider_instance_id,
            PermissionType.EDIT,
            PermissionType.EXECUTE,
        ):
            raise HTTPException(
                status_code=403, detail="Not authorized to use this account"
            )
        # Server authority that sees live rows only: a ROOT read outside
        # live_reads would hand back a deleted account, or a deleted
        # provider, as if it were live.
        instance = ProviderInstanceModel.model_validate(
            ProviderInstanceManager.trusted(self.model_registry).get(
                id=provider_instance_id
            ),
            from_attributes=True,
        )
        if instance.enabled is False:
            raise InvalidInputExternalError("This account is disabled")
        provider = ProviderManager.trusted(self.model_registry).get(
            id=instance.provider_id
        )
        from zephyrex.extensions.ai_tuning.EXT_AI_Tuning import EXT_AI_Tuning

        for candidate in EXT_AI_Tuning.providers:
            if candidate.name == provider.name and issubclass(
                candidate, AbstractTuningProvider
            ):
                return candidate, instance
        raise InvalidInputExternalError(
            f"{provider_instance_id} is not a fine-tuning account"
        )

    async def submit(
        self,
        *,
        provider_instance_id: str,
        base_model: str,
        training_data: str,
        validation_data: Optional[str] = None,
        suffix: Optional[str] = None,
        n_epochs: Optional[int] = None,
        batch_size: Optional[int] = None,
        learning_rate_multiplier: Optional[float] = None,
        seed: Optional[int] = None,
    ) -> Any:
        """Check everything, then upload and start the job: the record.
        The checks (the datasets parsed line by line, up to their cap) and
        the account lookup run off the event loop."""
        checked: _Submission = await call_off_loop(
            self._checked_submission,
            provider_instance_id,
            base_model,
            training_data,
            validation_data,
            suffix,
            n_epochs,
            batch_size,
            learning_rate_multiplier,
            seed,
        )
        provider, instance = checked.provider, checked.instance
        model, named = checked.model, checked.suffix
        training, validation = checked.training, checked.validation
        uploaded = await provider.upload_dataset(instance, training, "training.jsonl")
        validation_file_id = None
        if validation is not None:
            validation_file_id = (
                await provider.upload_dataset(instance, validation, "validation.jsonl")
            )["file_id"]
        job = await provider.create_job(
            instance,
            model,
            uploaded["file_id"],
            validation_file_id,
            named,
            checked.hyperparameters,
            checked.seed,
        )
        return await call_off_loop(
            self.create,
            **job,
            provider=provider.name,
            provider_instance_id=provider_instance_id,
            suffix=named,
            refreshed_at=datetime.now(UTC),
        )

    def mirror(self, record: Any, job: Dict[str, Any]) -> Any:
        """``record`` updated to the provider's ``job``."""
        return self.update(
            record.id,
            **{key: job.get(key) for key in MIRRORED},
            refreshed_at=datetime.now(UTC),
        )

    def _checked_submission(
        self,
        provider_instance_id: str,
        base_model: str,
        training_data: str,
        validation_data: Optional[str],
        suffix: Optional[str],
        n_epochs: Optional[int],
        batch_size: Optional[int],
        learning_rate_multiplier: Optional[float],
        seed: Optional[int],
    ) -> _Submission:
        """Everything submit checks before it calls the provider."""
        model = checked_model(base_model)
        named = checked_suffix(suffix)
        hyperparameters = checked_hyperparameters(
            n_epochs, batch_size, learning_rate_multiplier
        )
        chosen_seed = checked_seed(seed)
        training = checked_dataset(training_data)
        validation = (
            None
            if validation_data is None
            else checked_dataset(validation_data, "validation_data")
        )
        provider, instance = self.account(provider_instance_id, spend=True)
        return _Submission(
            provider,
            instance,
            model,
            named,
            hyperparameters,
            chosen_seed,
            training,
            validation,
        )

    def _job_account(
        self, job_id: str, edit: bool = False
    ) -> Tuple[Any, Type[AbstractTuningProvider], ProviderInstanceModel]:
        """The job (one the requester may edit, with ``edit``) and its
        account's provider and instance."""
        record = self.editable(job_id) if edit else self.get(id=job_id)
        provider, instance = self.account(record.provider_instance_id)
        return record, provider, instance

    async def refresh(self, job_id: str) -> Any:
        record, provider, instance = await call_off_loop(
            self._job_account, job_id, edit=True
        )
        job = await provider.get_job(instance, record.provider_job_id)
        return await call_off_loop(self.mirror, record, job)

    async def cancel(self, job_id: str) -> Any:
        record, provider, instance = await call_off_loop(
            self._job_account, job_id, edit=True
        )
        job = await provider.cancel_job(instance, record.provider_job_id)
        return await call_off_loop(self.mirror, record, job)

    async def events(
        self, job_id: str, after: Optional[str], limit: int
    ) -> JobEventsPage:
        record, provider, instance = await call_off_loop(self._job_account, job_id)
        page = await provider.job_events(
            instance, record.provider_job_id, after, checked_limit(limit)
        )
        return JobEventsPage.model_validate(page)

    async def checkpoints(
        self, job_id: str, after: Optional[str], limit: int
    ) -> JobCheckpointsPage:
        record, provider, instance = await call_off_loop(self._job_account, job_id)
        page = await provider.job_checkpoints(
            instance, record.provider_job_id, after, checked_limit(limit)
        )
        return JobCheckpointsPage.model_validate(page)

    async def provider_jobs(
        self, provider_instance_id: str, after: Optional[str], limit: int
    ) -> ProviderJobsPage:
        provider, instance = await call_off_loop(
            self.account, provider_instance_id, spend=True
        )
        page = await provider.list_jobs(instance, after, checked_limit(limit))
        return ProviderJobsPage.model_validate(page)

    @custom_route(
        method="POST",
        path="/submit",
        input_model=SubmitTuningJob,
        output_model=TuningJobModel,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="Upload a dataset to an account and start a fine-tuning job",
        expose_in=(ExposeIn.REST,),
    )
    async def submit_route(self, body: SubmitTuningJob) -> Any:
        with provider_answers():
            return await self.submit(**body.model_dump())

    @custom_route(
        method="POST",
        path="/{job_id}/refresh",
        input_model=JobAction,
        output_model=TuningJobModel,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="Read a job's state from its provider and record it",
        expose_in=(ExposeIn.REST,),
    )
    async def refresh_route(self, job_id: str, body: JobAction) -> Any:
        with provider_answers():
            return await self.refresh(job_id)

    @custom_route(
        method="POST",
        path="/{job_id}/cancel",
        input_model=JobAction,
        output_model=TuningJobModel,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="Cancel a job at its provider",
        expose_in=(ExposeIn.REST,),
    )
    async def cancel_route(self, job_id: str, body: JobAction) -> Any:
        with provider_answers():
            return await self.cancel(job_id)

    @custom_route(
        method="GET",
        path="/{job_id}/events",
        output_model=JobEventsPage,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="A job's events at its provider, newest first",
        expose_in=(ExposeIn.REST,),
    )
    async def events_route(
        self, job_id: str, after: Optional[str] = None, limit: int = 20
    ) -> JobEventsPage:
        with provider_answers():
            return await self.events(job_id, after, limit)

    @custom_route(
        method="GET",
        path="/{job_id}/checkpoints",
        output_model=JobCheckpointsPage,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="A job's checkpoints, each usable as a model",
        expose_in=(ExposeIn.REST,),
    )
    async def checkpoints_route(
        self, job_id: str, after: Optional[str] = None, limit: int = 10
    ) -> JobCheckpointsPage:
        with provider_answers():
            return await self.checkpoints(job_id, after, limit)

    @custom_route(
        method="GET",
        path="/account/{provider_instance_id}/jobs",
        output_model=ProviderJobsPage,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="Every job on an account, as its provider lists them",
        expose_in=(ExposeIn.REST,),
    )
    async def provider_jobs_route(
        self, provider_instance_id: str, after: Optional[str] = None, limit: int = 20
    ) -> ProviderJobsPage:
        with provider_answers():
            return await self.provider_jobs(provider_instance_id, after, limit)

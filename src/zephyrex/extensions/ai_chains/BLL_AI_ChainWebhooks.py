# SPDX-License-Identifier: AGPL-3.0-or-later
"""Starting a chain, or one prompt, from outside by a signed call
(AGInfrastructure-Private #1).

A webhook is its owner's own record and names one chain or one prompt; what
it names never changes. Calls are signed as for an agent's webhook trigger
(``ai_agents.EventSources``): its secret is made by the server, shown once
(``POST /v1/chain-webhook/{id}/secret``; a new one retires the old) and kept
encrypted, and a call that is unsigned, stale or replayed is one same 401.

A call to ``POST /v1/chain-webhook/{id}/fire`` carries a JSON object: the
run's inputs, or the values of the prompt's ``{VARIABLE}``s. It acts as the
webhook's owner, never as a session the call carries, and under what that
owner may do at that moment: one who can no longer run the chain or read the
prompt starts nothing, and neither does one whose account is inactive.

A chain's caller learns its run's id and status; what the run made is read
from the run, by whoever may read it. A prompt leaves no record, so its
caller is given the answer."""

import json
import re
from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional

from fastapi import HTTPException, Request
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    WEBHOOK_RATE_LIMIT,
    NoParameters,
    WebhookEvent,
)
from zephyrex.extensions.ai_agents.EventSources import (
    MAX_WEBHOOK_BODY_BYTES,
    WEBHOOK_SIGNING,
    WEBHOOK_TOO_LARGE,
    new_webhook_secret,
)
from zephyrex.extensions.ai_chains.BLL_AI_Chains import ChainManager, ChainModel
from zephyrex.extensions.ai_chains.ChainEngine import ai_chat
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptManager, PromptModel
from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.InboundSecurity import rate_limit
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.lib.RecordTarget import can_edit
from zephyrex.lib.RequestBody import capped_body
from zephyrex.lib.SecretEncryption import decrypt_secret, encrypt_secret
from zephyrex.lib.SessionCookies import accept_cross_site_writes
from zephyrex.lib.SignedRequests import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    lower_case_headers,
    unsigned,
)
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import each_created, owned_by
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import db_for, live_row, root_id, root_update
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.registry import BaseModel

FIRE_PATH = "/{webhook_id}/fire"


class ChainWebhookModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    ChainModel.Reference.Optional,
    PromptModel.Reference.Optional,
    metaclass=ModelMeta,
):
    name: Optional[str] = Field(None, description="What calls it, for its owner")
    enabled: bool = Field(True, description="Whether its calls start anything")
    # Write-only: excluded from every serialization; the endpoint reads it.
    secret: Optional[str] = Field(
        None,
        exclude=True,
        description="Set by the server: its signing secret, encrypted",
    )
    last_fired_at: Optional[datetime] = Field(
        None,
        description="Set by the server: when a call last started something",
        json_schema_extra={"bookkeeping": True},
    )
    fire_count: int = Field(
        0,
        description="Set by the server: how many calls started something",
        json_schema_extra={"bookkeeping": True},
    )

    table_comment: ClassVar[str] = (
        "A ChainWebhook starts a chain or a prompt from outside, by a signed call"
    )

    class Create(
        BaseModel,
        UserModel.Reference.ID.Optional,
        ChainModel.Reference.ID.Optional,
        PromptModel.Reference.ID.Optional,
    ):
        name: Optional[str] = Field(None, max_length=200)
        enabled: bool = True

    class Update(BaseModel):
        name: Optional[str] = Field(None, max_length=200)
        enabled: Optional[bool] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        ChainModel.Reference.ID.Search,
        PromptModel.Reference.ID.Search,
    ):
        enabled: Optional[bool] = None


class ChainWebhookSecret(RouteModel):
    webhook_id: str
    secret: str = Field(..., description="Shown once: signs every call")
    timestamp_header: str
    signature_header: str


class ChainWebhookFired(RouteModel):
    status: str = Field(..., description="How the chain's run or the prompt ended")
    chain_run_id: Optional[str] = Field(None, description="The run, for a chain")
    answer: Optional[str] = Field(None, description="The model's answer, for a prompt")


class ChainWebhookManager(AbstractBLLManager, RouterMixin):
    _model = ChainWebhookModel

    prefix: ClassVar[Optional[str]] = "/v1/chain-webhook"
    tags: ClassVar[Optional[List[str]]] = ["Chain Webhook Management"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create(self, **kwargs: Any) -> Any:
        """Webhooks owned by the requester. A call from outside runs as the
        owner, so that is never ROOT or SYSTEM: they name a user."""
        owned = owned_by(self.requester.id, owner_never_internal=True)
        return super().create(**each_created(kwargs, owned))

    def create_validation(self, entity: Any) -> None:
        """It names one chain its maker may run, or one prompt they can read."""
        if bool(entity.chain_id) == bool(entity.prompt_id):
            raise HTTPException(
                status_code=422, detail="A webhook starts one chain or one prompt"
            )
        requester_id = str(self.requester.id)
        if entity.prompt_id:
            PromptManager(
                requester_id=requester_id, model_registry=self.model_registry
            ).get(id=entity.prompt_id)
            return
        ChainManager(requester_id=requester_id, model_registry=self.model_registry).get(
            id=entity.chain_id
        )
        if not can_edit(self.model_registry, requester_id, "chain", entity.chain_id):
            raise HTTPException(
                status_code=403, detail="Only someone who may edit a chain runs it"
            )

    def rotate_secret(self, id: str) -> ChainWebhookSecret:
        """A new signing secret; the old one stops working."""
        if self.get(id=id).user_id != str(self.requester.id):
            raise HTTPException(
                status_code=403, detail="Only a webhook's owner gets its secret"
            )
        secret = new_webhook_secret()
        root_update(
            ChainWebhookModel, self.model_registry, id, secret=encrypt_secret(secret)
        )
        return ChainWebhookSecret(
            webhook_id=id,
            secret=secret,
            timestamp_header=TIMESTAMP_HEADER,
            signature_header=SIGNATURE_HEADER,
        )

    @custom_route(
        method="POST",
        path="/{webhook_id}/secret",
        input_model=NoParameters,
        output_model=ChainWebhookSecret,
        authentication_type="jwt",
        openapi_tags=("Chain Webhook Management",),
        summary="A new signing secret for a webhook of yours, shown once",
        expose_in=(ExposeIn.REST,),
    )
    def secret_route(self, webhook_id: str) -> ChainWebhookSecret:
        return self.rotate_secret(webhook_id)

    @custom_route(
        method="POST",
        path=FIRE_PATH,
        input_model=WebhookEvent,
        output_model=ChainWebhookFired,
        authentication_type="none",
        openapi_tags=("Chain Webhook Management",),
        summary="Start the webhook's chain or prompt: a POST signed with its secret",
        description=(
            "The body is a JSON object: the run's inputs, or the values of the "
            "prompt's variables. The X-Zephyrex-Signature header is sha256=<hex "
            "HMAC-SHA256 of '<X-Zephyrex-Timestamp>.' + the raw body>, keyed by "
            "the webhook's secret; the timestamp (Unix seconds) must be recent. "
            "401 for a bad, stale or replayed signature."
        ),
        expose_in=(ExposeIn.REST,),
    )
    @rate_limit(WEBHOOK_RATE_LIMIT, scope="(ip, endpoint)")
    async def fire_route(self, webhook_id: str, request: Request) -> ChainWebhookFired:
        return await receive(self.model_registry, webhook_id, request)


# Called by other servers, which have no session here: a call is
# authenticated by its signature alone, never a cookie.
accept_cross_site_writes(
    re.escape(ChainWebhookManager.prefix or "")
    + FIRE_PATH.replace("{webhook_id}", "[^/]+")
)


def _object(body: bytes) -> Dict[str, Any]:
    """The call's JSON object. NaN and the infinities, which Python reads,
    are not JSON and no database keeps them."""

    def refuse(constant: str) -> None:
        raise ValueError(constant)

    try:
        sent = json.loads(body.decode("utf-8"), parse_constant=refuse)
    except (ValueError, RecursionError):
        sent = None
    if not isinstance(sent, dict):
        raise HTTPException(
            status_code=400, detail="A webhook body is a JSON object in UTF-8"
        )
    return sent


def _owner_is_active(model_registry: Any, user_id: str) -> bool:
    return (
        live_row(
            UserModel,
            model_registry,
            where=lambda db: [db.id == user_id, db.active.is_(True)],
        )
        is not None
    )


def _count(model_registry: Any, webhook: ChainWebhookModel) -> None:
    db_for(ChainWebhookModel, model_registry).touch(
        requester_id=root_id(),
        model_registry=model_registry,
        id=webhook.id,
        values={
            "last_fired_at": datetime.now(timezone.utc),
            "fire_count": (webhook.fire_count or 0) + 1,
        },
    )


async def receive(
    model_registry: Any, webhook_id: str, request: Request
) -> ChainWebhookFired:
    """Verify a call to the webhook, then run what it names as its owner."""
    body = await capped_body(request, MAX_WEBHOOK_BODY_BYTES, WEBHOOK_TOO_LARGE)
    webhook = await call_off_loop(
        live_row,
        ChainWebhookModel,
        model_registry,
        where=lambda db: [db.id == webhook_id],
    )
    if webhook is None or not webhook.secret:
        raise unsigned()
    WEBHOOK_SIGNING.accept(
        decrypt_secret(webhook.secret),
        webhook.id,
        lower_case_headers(request.headers.items()),
        body,
    )
    if not webhook.enabled or not await call_off_loop(
        _owner_is_active, model_registry, webhook.user_id
    ):
        raise HTTPException(status_code=409, detail="The webhook is disabled")
    sent = _object(body)
    if webhook.chain_id:
        fired = await _run_chain(model_registry, webhook, sent)
    else:
        fired = await _run_prompt(model_registry, webhook, sent)
    await call_off_loop(_count, model_registry, webhook)
    return fired


async def _run_chain(
    model_registry: Any, webhook: ChainWebhookModel, inputs: Dict[str, Any]
) -> ChainWebhookFired:
    chains = await call_off_loop(
        ChainManager, requester_id=webhook.user_id, model_registry=model_registry
    )
    run = await chains.run(webhook.chain_id, inputs)
    return ChainWebhookFired(status=run.status, chain_run_id=run.id)


async def _run_prompt(
    model_registry: Any, webhook: ChainWebhookModel, values: Dict[str, Any]
) -> ChainWebhookFired:
    prompts = await call_off_loop(
        PromptManager, requester_id=webhook.user_id, model_registry=model_registry
    )
    texts = {
        name: value if isinstance(value, str) else json.dumps(value)
        for name, value in values.items()
    }
    built = await call_off_loop(prompts.build, webhook.prompt_id, texts)
    if built["missing"]:
        raise HTTPException(
            status_code=422,
            detail=f"The prompt's {', '.join(built['missing'])} have no value",
        )
    try:
        answer = await ai_chat(
            [{"role": "user", "content": built["text"]}], str(webhook.user_id)
        )
    except BaseExternalError as failed:
        # The caller is outside: why the owner's model failed is the log's.
        logger.warning("Chain webhook %s: no answer: %s", webhook.id, failed)
        raise HTTPException(
            status_code=502, detail="The model did not answer"
        ) from None
    content = answer.get("message", {}).get("content") or ""
    return ChainWebhookFired(status="succeeded", answer=content)

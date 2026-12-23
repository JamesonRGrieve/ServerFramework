# SPDX-License-Identifier: AGPL-3.0-or-later
"""#94 - proving a signed-in user's email with a verify link.

``POST /v1/auth/email-verification/send`` mails the requester a link to
their current address; redeeming its token (``POST .../redeem``, or ``GET
.../redeem?token=`` from the link itself) records the address as verified
(``users.email_verified_at``, logic/BLL_Auth/email_verified.py) while the
account still has it. The token is the one-time shape magic links use
(``OneTimeTokenMixin``): single-use, expiring, stored hashed. Sending is
limited per user and per address (``EMAIL_VERIFICATION_MAX_PER_HOUR``).
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ClassVar, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.extensions.IdentityLink import register_authenticator
from zephyrex.lib.CustomRoute import custom_route
from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env
from zephyrex.lib.LinkToken import token_link
from zephyrex.lib.InboundSecurity import DEFAULT_AUTH_RATE_LIMIT, rate_limit
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import InvalidGrantError, OneTimeTokenMixin, UserModel
from zephyrex.logic.BLL_Auth.email_verified import mark_email_verified
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin

TAGS = ("Email Verification",)

# Test-visible send listeners: tests capture the link that would otherwise
# reach the user through the email extension.
_send_listeners: List[Callable[..., None]] = []


def register_send_listener(listener: Callable[..., None]) -> None:
    _send_listeners.append(listener)


def clear_send_listeners() -> None:
    _send_listeners.clear()


class EmailVerificationSend(BaseModel):
    """No body: the link goes to the signed-in user's current address."""


class EmailVerificationSendResponse(BaseModel):
    status: str = Field(
        ..., description="'sent', or 'already_verified' when there is nothing to prove"
    )


class EmailVerificationRedeem(BaseModel):
    token: str = Field(..., description="The raw token from the emailed link")


class EmailVerificationRedeemResponse(BaseModel):
    verified: bool = Field(..., description="Whether the address is now verified")
    email: str = Field(..., description="The address the link proved")


class EmailVerificationTokenModel(
    ApplicationModel,
    UpdateMixinModel,
    OneTimeTokenMixin,
    metaclass=ModelMeta,
):
    """Verify-link tokens. Stored hashed; the raw code reaches the user only
    in the emailed link."""

    user_id: str = Field(..., description="The account whose email the link proves")
    email: str = Field(
        ..., description="The address the link was sent to, and the only one it proves"
    )

    table_comment: ClassVar[str] = "Email verify-link one-time tokens (#94)"

    class Create(BaseModel):
        user_id: str
        email: str
        code_hash: str
        code_salt: str
        code_fingerprint: Optional[str] = None
        expires_at: datetime
        is_used: bool = False
        used_at: Optional[datetime] = None
        created_ip: Optional[str] = None

    class Update(BaseModel):
        is_used: Optional[bool] = None
        used_at: Optional[datetime] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        user_id: Optional[StringSearchModel] = None
        email: Optional[StringSearchModel] = None
        is_used: Optional[bool] = None
        expires_at: Optional[DateSearchModel] = None


class EmailVerificationManager(AbstractBLLManager, RouterMixin):
    _model = EmailVerificationTokenModel

    prefix: ClassVar[Optional[str]] = "/v1/auth/email-verification"
    tags: ClassVar[Optional[List[str]]] = list(TAGS)
    auth_type: ClassVar[AuthType] = AuthType.NONE
    routes_to_register: ClassVar[Optional[List]] = []  # No generated CRUD routes

    def _db(self) -> Any:
        return EmailVerificationTokenModel.DB(self.model_registry.DB.manager.Base)

    def _ttl_minutes(self) -> int:
        return int(env("EMAIL_VERIFICATION_TTL_MINUTES") or 60)

    def _max_per_hour(self) -> int:
        return int(env("EMAIL_VERIFICATION_MAX_PER_HOUR") or 5)

    def _sent_in_the_last_hour(self, *filters: Any) -> int:
        """Links matching ``filters`` sent in the last hour. The window is
        compared here, in UTC, as the token expiry is (OneTimeTokenMixin):
        a stored timestamp's zone is not the database's to guess."""
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        # The database bounds the read (a day's slack covers any zone a
        # stored timestamp was written in), so a user's whole history of
        # links is not read to count one hour of it.
        db = self._db()
        rows = db.list(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            filters=[*filters, db.created_at >= since - timedelta(days=1)],
            return_type="dto",
            override_dto=EmailVerificationTokenModel,
        )
        return sum(
            1
            for row in rows or []
            if row.created_at is not None and ensure_utc(row.created_at) >= since
        )

    def send_verification(self) -> EmailVerificationSendResponse:
        """Mail the requester a link proving their current email."""
        requester = self.optional_requester
        if requester is None:
            raise HTTPException(status_code=401, detail="Sign in to verify your email")
        user_id = str(requester.id)
        user = UserModel.DB(self.model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=user_id,
            allow_nonexistent=True,
        )
        email = None if user is None else user["email"]
        if not email:
            raise HTTPException(
                status_code=400, detail="The account has no email address to verify"
            )
        if user["email_verified_at"] is not None:
            return EmailVerificationSendResponse(status="already_verified")
        TokenDB = self._db()
        limit = self._max_per_hour()
        if (
            self._sent_in_the_last_hour(TokenDB.user_id == user_id) >= limit
            or self._sent_in_the_last_hour(TokenDB.email == email) >= limit
        ):
            raise HTTPException(
                status_code=429,
                detail="Too many verify links were sent; try again later",
            )
        raw_code, token = OneTimeTokenMixin.generate(ttl_minutes=self._ttl_minutes())
        TokenDB.create(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            user_id=user_id,
            email=email,
            code_hash=token.code_hash,
            code_salt=token.code_salt,
            code_fingerprint=token.code_fingerprint,
            expires_at=token.expires_at,
            is_used=False,
            used_at=None,
            created_ip=None,
        )
        self._send(email, raw_code)
        return EmailVerificationSendResponse(status="sent")

    def _send(self, email: str, raw_token: str) -> None:
        """Email the link through the email extension (when loaded) and
        notify any registered listeners, the test seam."""
        client_page = env("EMAIL_VERIFICATION_BASE_URL")
        base = client_page or f"{env('APP_URI')}{self.prefix}/redeem"
        verify_url = token_link(base, raw_token, to_server=not client_page)
        for listener in list(_send_listeners):
            listener(email=email, verify_url=verify_url, raw_token=raw_token)
        if "email" not in self.model_registry.loaded_extension_names():
            logger.warning(
                "auth_email_verification: the email extension is not loaded, so "
                "the verify link cannot be delivered"
            )
            return
        from zephyrex.extensions.email.EXT_EMail import EXT_EMail

        EXT_EMail.queue_email(
            email,
            f"Verify your email for {env('APP_NAME')}",
            "Use this link to confirm this is your email address. It works once "
            f"and expires in {self._ttl_minutes()} minutes.\n\n{verify_url}\n\n"
            "If you did not ask for this, you can ignore this email.",
        )

    def redeem(self, token: str) -> EmailVerificationRedeemResponse:
        """Spend ``token`` and record its address as verified: 401 for a
        token unknown, spent or expired; 409 when the account no longer has
        the address the link was sent to (the token is spent either way)."""
        TokenDB = self._db()
        matched = OneTimeTokenMixin.resolve(
            TokenDB,
            lambda filters: TokenDB.list(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                filters=filters,
                return_type="dto",
                override_dto=EmailVerificationTokenModel,
            ),
            token,
        )
        if matched is None:
            raise InvalidGrantError(detail="Invalid or expired verify link")
        TokenDB.update(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=matched.id,
            new_properties={"is_used": True, "used_at": datetime.now(timezone.utc)},
        )
        if not mark_email_verified(matched.user_id, matched.email, self.model_registry):
            raise HTTPException(
                status_code=409,
                detail="The account's email has changed since this link was sent",
            )
        return EmailVerificationRedeemResponse(verified=True, email=matched.email)

    @custom_route(
        method="POST",
        path="/send",
        input_model=EmailVerificationSend,
        output_model=EmailVerificationSendResponse,
        authentication_type="jwt",
        openapi_tags=TAGS,
        summary="Email the signed-in user a link that verifies their address",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="user")
    def send_route(self) -> EmailVerificationSendResponse:
        return self.send_verification()

    @custom_route(
        method="POST",
        path="/redeem",
        input_model=EmailVerificationRedeem,
        output_model=EmailVerificationRedeemResponse,
        authentication_type="none",
        openapi_tags=TAGS,
        summary="Redeem a verify link's token",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def redeem_route(
        self, body: EmailVerificationRedeem
    ) -> EmailVerificationRedeemResponse:
        return self.redeem(body.token)

    @custom_route(
        method="GET",
        path="/redeem",
        output_model=EmailVerificationRedeemResponse,
        authentication_type="none",
        openapi_tags=TAGS,
        summary="Redeem a verify link opened from its email",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def redeem_link_route(self, token: str) -> EmailVerificationRedeemResponse:
        return self.redeem(token)


# A deleted account's pending verify links go with it; a merge drops the
# absorbed account's.
register_authenticator(
    "auth_email_verification",
    EmailVerificationTokenModel,
    secrets=("code_fingerprint",),
)

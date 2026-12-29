# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import hmac
import re
import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ClassVar, Dict, List, Optional, Tuple, Union

import bcrypt
import jwt
from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator
from sqlalchemy import update

from zephyrex.logic.AbstractLogicManager import child_manager
from zephyrex.extensions.IdentityLink import register_authenticator
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.DateTimeUtils import ensure_utc, utc_now
from zephyrex.lib.Environment import env, env_is_set
from zephyrex.lib.InboundSecurity import (
    DEFAULT_AUTH_RATE_LIMIT,
    LockoutPolicy,
    LockoutTracker,
    rate_limit,
    within_limit,
)
from zephyrex.lib.Logging import logger
from zephyrex.lib.PendingRows import claim_once, register_lapsed_rows, sweep_if_due
from zephyrex.lib.SingleUseToken import read_single_use_token
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin, RouteType

# Encryption-at-rest for ``totp_secret``. Implementation lives in the shared
# helper so every extension that persists secrets uses the same envelope and
# fail-fast policy. ``ALLOW_PLAINTEXT_SECRETS=true`` is the only path that
# permits plaintext storage, and only outside production/staging.
from zephyrex.lib.SecretEncryption import (
    decrypt_secret as decrypt_totp_secret,
    encrypt_secret as encrypt_totp_secret,
)
from zephyrex.logic.BLL_Auth.recent_auth import require_recent_authentication
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    HookContext,
    HookTiming,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
    hook_bll,
)
from zephyrex.logic.AbstractLogicManager.hooks import call_with_hooks
from zephyrex.logic.BLL_Auth import (
    MFAMethodSource,
    OneTimeTokenMixin,
    UserManager,
    UserModel,
    register_auth_observer,
    register_mfa_source,
    register_registration_extra,
)
from zephyrex.logic.BLL_Auth.user import MFA_CHALLENGE_AUDIENCE
from zephyrex.lib.ValidationErrors import field_error

# Recovery codes are two dash-joined groups: ``XXXXX-XXXXX``.
_RECOVERY_CODE_ALPHABET = string.ascii_uppercase + string.digits
_RECOVERY_CODE_GROUPS = 2
_RECOVERY_CODE_GROUP_LENGTH = 5
_RECOVERY_CODE_SHAPE = re.compile(
    "-".join([rf"[A-Z0-9]{{{_RECOVERY_CODE_GROUP_LENGTH}}}"] * _RECOVERY_CODE_GROUPS)
)


def _totp_digest(algorithm: str) -> Callable[..., Any]:
    """The hashlib constructor pyotp needs for a stored algorithm name
    ("SHA1"); pyotp's provisioning URI calls it, so a bare name fails."""
    digest = getattr(hashlib, algorithm.lower(), None)
    if digest is None:
        raise field_error(
            ("body", "algorithm"), f"Unsupported TOTP algorithm {algorithm}"
        )
    return digest  # type: ignore[no-any-return]


def totp_issuer_name() -> str:
    """The issuer an authenticator app files a TOTP seed under:
    MFA_ISSUER_NAME where the operator set one, else the app's APP_NAME."""
    if env_is_set("MFA_ISSUER_NAME"):
        return str(env("MFA_ISSUER_NAME")).strip()
    return str(env("APP_NAME"))


def _provisioning(method: Any, account: str) -> Dict[str, str]:
    """What an authenticator app needs to enrol ``method``, filed under
    ``account``: the otpauth:// URI a QR code holds, and the key to type."""
    import pyotp

    # Unpadded base32: the Key URI format omits padding, and several
    # authenticator apps reject it; pyotp re-pads when verifying.
    secret = decrypt_totp_secret(method.totp_secret).rstrip("=")
    uri = pyotp.TOTP(
        secret,
        digest=_totp_digest(method.totp_algorithm),
        digits=method.totp_digits,
        interval=method.totp_period,
    ).provisioning_uri(name=account, issuer_name=totp_issuer_name())
    return {"provisioning_uri": uri, "secret": secret}


# MFA method type constants
class MultifactorMethodType:
    TOTP = "totp"
    EMAIL = "email"
    SMS = "sms"


EMAIL_CODE_DIGITS = 6
# Codes one user may have sent, over all their methods.
EMAIL_CODE_SENDS = 5
EMAIL_CODE_SEND_WINDOW_SECONDS = 600
# Guesses at one code, right or wrong: after them it is spent.
EMAIL_CODE_TRIES = 5
# Codes an address nobody has proven may be sent, whoever asks: its user only
# typed it, so it may be a stranger's. A proven address is left out, or anyone
# could use up its owner's codes and keep them from signing in.
UNPROVEN_ADDRESS_SENDS = 10
UNPROVEN_ADDRESS_WINDOW_SECONDS = 86400
# One mailbox service under two names, which ignores dots before the @.
GMAIL_DOMAINS = ("gmail.com", "googlemail.com")
# Email methods one user may have waiting for their first code.
MAX_UNPROVEN_EMAIL_METHODS = 3


def email_codes_available(model_registry: Any) -> bool:
    """Whether this app can email a code: it loaded the email extension,
    and that extension has a root rotation to send through."""
    if "email" not in model_registry.loaded_extension_names():
        return False
    from zephyrex.extensions.email.EXT_EMail import EXT_EMail

    return EXT_EMail.root is not None


def _undelivered(method_type: Optional[str], model_registry: Any) -> bool:
    """Whether nothing here can deliver ``method_type``'s codes."""
    if method_type == MultifactorMethodType.EMAIL:
        return not email_codes_available(model_registry)
    return method_type == MultifactorMethodType.SMS


def _email_address(value: str) -> str:
    """``value`` normalized as an email address; 422 when it is not one."""
    from email_validator import EmailNotValidError, validate_email

    address = UserManager._normalize_identifier(value)
    try:
        validate_email(address, check_deliverability=False)
    except EmailNotValidError as exc:
        raise field_error(
            ("body", "identifier"), f"Invalid email format: {exc}"
        ) from exc
    return address


def _mailbox(address: str) -> str:
    """What an address's sends are counted under: its fingerprint, the same
    for every ``+tag`` of one mailbox and every dotting of a Gmail one."""
    local, _, domain = address.strip().lower().rpartition("@")
    local = local.split("+")[0]
    if domain in GMAIL_DOMAINS:
        local, domain = local.replace(".", ""), GMAIL_DOMAINS[0]
    return OneTimeTokenMixin.fingerprint(f"mfa-mail:{local}@{domain}")


# Security and audit hooks for MFA operations
def security_validation_hook(context: HookContext) -> None:
    """Security validation for all MFA manager operations."""
    manager = context.manager
    method_name = context.method_name

    # Ensure requester has permission for MFA operations
    if not hasattr(manager.requester, "id"):
        raise HTTPException(
            status_code=401, detail="Authentication required for MFA operations"
        )

    # For operations targeting specific users, ensure authorization
    if hasattr(manager, "target_user_id") and manager.target_user_id:
        if manager.target_user_id != manager.requester.id:
            # Additional authorization check could be added here
            logger.warning(
                f"User {manager.requester.id} accessing MFA for user {manager.target_user_id}"
            )


def audit_mfa_operations(context: HookContext) -> None:
    """Audit logging for all MFA operations."""
    manager = context.manager
    method_name = context.method_name
    requester_id = manager.requester.id

    if context.timing == HookTiming.BEFORE:
        # Log operation start
        logger.info(f"MFA operation started: {method_name} by user {requester_id}")

        # Store audit data for after hook
        context.condition_data["audit_start"] = datetime.now(timezone.utc)
        context.condition_data["method"] = method_name
        context.condition_data["requester"] = requester_id

    elif context.timing == HookTiming.AFTER:
        # Log operation completion
        duration = datetime.now(timezone.utc) - context.condition_data["audit_start"]
        success = context.result is not None

        logger.info(
            f"MFA operation completed: {method_name} by user {requester_id}, "
            f"success={success}, duration={duration.total_seconds():.3f}s"
        )

        # For sensitive operations, log additional details
        if method_name in [
            "create",
            "delete",
            "verify_mfa_code",
            "verify_recovery_code",
        ]:
            # Could integrate with audit system here
            logger.warning(f"Sensitive MFA operation: {method_name} by {requester_id}")


# M-3 — process-shared (NOT manager-instance) lockout tracker. The
# previous implementation kept the dict on ``manager._rate_limit_tracker``,
# which was rebuilt per request, so the rate-limit hook never tripped.
# Multi-worker deployments should swap this for a shared backend the
# same way ``UserManager._lockout_tracker`` is intended to be (Item 71c).
_MFA_VERIFY_LOCKOUT = LockoutTracker(
    LockoutPolicy(failures_per_window=5, window_seconds=60, lockout_seconds=300)
)


def mfa_rate_limiting_hook(context: HookContext) -> None:
    """Lockout-tracker brake on MFA verification attempts.

    5 verification attempts within a 60s sliding window from the same
    requester puts ``(requester_id, "mfa_verify")`` into a 5-minute
    lockout. The hook is BEFORE-timed: a tripped lockout returns 429
    before the verify path even runs. The hook does not record a
    failure here — verification methods themselves call
    ``record_failure`` on a wrong code; this hook is the gate that
    refuses subsequent attempts once the policy has tripped.
    """
    method_name = context.method_name
    if method_name not in ("verify_mfa_code", "verify_recovery_code"):
        return
    manager = context.manager
    requester = manager.optional_requester
    if requester is None or requester.id is None:
        return
    actor_key = str(requester.id)
    flow = "mfa_verify"
    if _MFA_VERIFY_LOCKOUT.is_locked(actor_key, flow):
        logger.warning(f"Rate limit exceeded for MFA verification by user {actor_key}")
        raise HTTPException(
            status_code=429,
            detail="Too many verification attempts. Please wait before trying again.",
        )


class MultifactorMethodModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    method_type: str = Field(..., description="Type of MFA method (totp, email, sms)")
    identifier: Optional[str] = Field(
        None, description="Phone number for SMS or backup email"
    )
    # Write-only: the (encrypted) shared secret is never returned.
    totp_secret: Optional[str] = Field(
        None, exclude=True, description="Secret key for TOTP method (write-only)"
    )
    totp_algorithm: str = Field("SHA1", description="TOTP algorithm")
    totp_digits: int = Field(6, description="Number of digits in TOTP code")
    totp_period: int = Field(30, description="TOTP code validity period in seconds")
    is_enabled: bool = Field(True, description="Whether this MFA method is enabled")
    is_primary: bool = Field(
        False, description="Whether this is the primary MFA method"
    )
    always_ask: bool = Field(False, description="Whether to always ask for this method")
    last_used: Optional[datetime] = Field(
        None,
        description="When this method was last used",
        json_schema_extra={"bookkeeping": True},
    )
    verification: bool = Field(False, description="Whether this method is verified")
    verification_expires_at: Optional[datetime] = Field(
        None, description="When verification expires"
    )

    @model_validator(mode="after")
    def validate_method_type(self):
        valid_methods = [
            MultifactorMethodType.TOTP,
            MultifactorMethodType.EMAIL,
            MultifactorMethodType.SMS,
        ]
        if self.method_type not in valid_methods:
            raise ValueError(
                f"Invalid method type '{self.method_type}'. Must be one of: {', '.join(valid_methods)}"
            )
        return self

    class Create(BaseModel, UserModel.Reference.ID.Optional):
        method_type: str = Field(
            ..., description="Type of MFA method (totp, email, sms)"
        )
        identifier: Optional[str] = Field(
            None, description="Phone number or email for SMS/email methods"
        )
        is_primary: bool = Field(
            False, description="Whether this is the primary MFA method"
        )
        always_ask: bool = Field(
            False, description="Whether to always ask for this method"
        )
        # M-4 — ``totp_secret`` is the server-generated TOTP seed. The
        # field stays on the schema because ``create_validation``
        # populates it before persist, but it is REJECTED at the manager
        # boundary (``MultifactorMethodManager.create``) when supplied by
        # a non-ROOT caller. A client cannot pre-image a backdoored
        # secret onto a victim's account.
        totp_secret: Optional[str] = Field(
            None,
            description=(
                "Server-populated TOTP seed. Client-supplied values are "
                "refused; the manager generates a fresh seed on create."
            ),
        )
        totp_algorithm: Optional[str] = Field("SHA1", description="TOTP algorithm")
        totp_digits: Optional[int] = Field(
            6, description="Number of digits in TOTP code"
        )
        totp_period: Optional[int] = Field(
            30, description="TOTP code validity period in seconds"
        )

        @model_validator(mode="after")
        def validate_method_type_and_identifier(self):
            # Validate method type
            valid_methods = [
                MultifactorMethodType.TOTP,
                MultifactorMethodType.EMAIL,
                MultifactorMethodType.SMS,
            ]
            if self.method_type not in valid_methods:
                raise ValueError(
                    f"Invalid method type '{self.method_type}'. Must be one of: {', '.join(valid_methods)}"
                )

            # Validate identifier requirement
            if self.method_type in [
                MultifactorMethodType.EMAIL,
                MultifactorMethodType.SMS,
            ]:
                if not self.identifier:
                    raise ValueError(
                        f"Identifier is required for {self.method_type} method"
                    )
            return self

    # A method can't be moved to another user, and disabling one is the
    # code-gated POST /{id}/disable, not a field update.
    class Update(BaseModel):
        identifier: Optional[str] = Field(
            None, description="Phone number or email for SMS/email methods"
        )
        is_primary: Optional[bool] = Field(
            None, description="Whether this is the primary MFA method"
        )
        always_ask: Optional[bool] = Field(
            None, description="Whether to always ask for this method"
        )

    class Search(
        ApplicationModel.Search, UpdateMixinModel.Search, UserModel.Reference.ID.Search
    ):
        method_type: Optional[str] = None
        identifier: Optional[StringSearchModel] = None
        is_enabled: Optional[bool] = None
        is_primary: Optional[bool] = None
        verification: Optional[bool] = None
        last_used: Optional[DateSearchModel] = None


DEFAULT_RECOVERY_CODE_COUNT = 10


class MFACodeRequest(BaseModel):
    """A current TOTP code or a recovery code. A number is taken as its
    digits; other fields are ignored, as they always were."""

    model_config = ConfigDict(extra="allow")
    code: Optional[Union[str, int]] = Field(None, description="The code")


class NoDetails(BaseModel):
    """The body of an action that needs nothing more than its path."""


class MFACodeSentResponse(BaseModel):
    status: str = Field(..., description="accepted: the code is on its way")


class MFALoginCodeRequest(BaseModel):
    """Which of a challenged login's methods to send a code to."""

    challenge_token: str = Field(..., description="From the login's MFA challenge")
    method_id: str = Field(..., description="An email method the challenge listed")


class RecoveryCodesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    count: Optional[int] = Field(
        None, description=f"How many (default {DEFAULT_RECOVERY_CODE_COUNT})"
    )


class RecoveryCodesResponse(RootModel[List[str]]):
    """The new recovery codes, shown once."""


class MFAVerifiedResponse(BaseModel):
    verified: bool


class MFADisabledResponse(BaseModel):
    disabled: bool


class TOTPProvisioningResponse(BaseModel):
    provisioning_uri: str = Field(..., description="The otpauth:// key URI")
    secret: str = Field(..., description="The unpadded base32 key")


# A route's body as the route binds it, or a dict from an in-process caller.
MFARouteBody = Optional[Union[BaseModel, Dict[str, Any]]]


def _body_fields(body: MFARouteBody) -> Dict[str, Any]:
    if body is None:
        return {}
    if isinstance(body, BaseModel):
        return body.model_dump()
    return dict(body)


def _code(body: MFARouteBody) -> str:
    return str(_body_fields(body).get("code") or "")


class MultifactorMethodManager(AbstractBLLManager, RouterMixin):
    _model = MultifactorMethodModel

    # RouterMixin configuration
    prefix: ClassVar[Optional[str]] = "/v1/user/mfa"
    tags: ClassVar[Optional[List[str]]] = ["Multi-Factor Authentication"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # M-4 — explicit allow-list. The default RouteType set exposes
    # SEARCH, which leaks identifiers and ``totp_secret`` to anyone
    # with read access; a user only needs to manage their own methods.
    # No generic DELETE: removing a verified method is the code-gated
    # POST /{id}/delete below.
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.CREATE,
        RouteType.UPDATE,
    ]
    # A method always belongs to its caller (root/system may set any owner).
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)
    # Set while a new account is given its first method: it has no session yet.
    signing_up = False
    # The action verbs below are typed @custom_route methods, REST only,
    # with the paths, verbs, statuses and answers they had as custom_routes
    # entries (MFA_route_shapes_test pins each). Their bodies are typed and
    # still accept a plain dict from in-process callers.

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/recovery/generate",
        input_model=RecoveryCodesRequest,
        output_model=RecoveryCodesResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Generate recovery codes for an MFA method",
    )
    def generate_recovery_codes_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> List[str]:
        """POST /v1/user/mfa/{id}/recovery/generate — new recovery codes."""
        method = self.get(id=mfa_method_id)
        if not method:
            raise HTTPException(status_code=404, detail="MFA method not found")
        count = _body_fields(body).get("count")
        count = int(DEFAULT_RECOVERY_CODE_COUNT if count is None else count)
        return self.recovery_codes.generate_recovery_codes(
            multifactor_method_id=mfa_method_id, count=count
        )

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/verify",
        input_model=MFACodeRequest,
        output_model=MFAVerifiedResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        step_up=True,
        summary="Verify an MFA code (a method's first needs a recent sign-in)",
    )
    def verify_mfa_code_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> Dict[str, bool]:
        """POST /v1/user/mfa/{id}/verify — verify an MFA code."""
        code = _code(body)
        return {"verified": self.verify_mfa_code(method_id=mfa_method_id, code=code)}

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/send",
        input_model=NoDetails,
        output_model=MFACodeSentResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Send a code to an email MFA method",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def send_mfa_code_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> Dict[str, str]:
        """POST /v1/user/mfa/{id}/send — email a code, to enrol the method
        or to disable or delete it."""
        return self.send_mfa_code(mfa_method_id)

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/recovery/verify",
        input_model=MFACodeRequest,
        output_model=MFAVerifiedResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Verify a recovery code",
    )
    def verify_recovery_code_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> Dict[str, bool]:
        """POST /v1/user/mfa/{id}/recovery/verify — verify a recovery code."""
        code = _code(body)
        return {
            "verified": self.recovery_codes.verify_recovery_code(
                multifactor_method_id=mfa_method_id, code=code
            )
        }

    @custom_route(
        method="GET",
        path="/{mfa_method_id}/totp/provisioning",
        output_model=TOTPProvisioningResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        step_up=True,
        summary="otpauth:// URI and key for an unverified TOTP method",
    )
    def totp_provisioning_route(self, mfa_method_id: str) -> Dict[str, str]:
        """GET /v1/user/mfa/{id}/totp/provisioning — what an authenticator
        app needs to enrol. Available only until the method is verified;
        after that the seed is never readable again."""
        method = self.get(id=mfa_method_id)
        self._require_recent_sign_in("set up a second factor")
        if method.method_type != MultifactorMethodType.TOTP:
            raise HTTPException(status_code=400, detail="Not a TOTP method")
        if method.verification:
            raise HTTPException(status_code=409, detail="Method is already enrolled")
        return _provisioning(method, self.requester.email or self.requester.id)

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/disable",
        step_up=True,
        input_model=MFACodeRequest,
        output_model=MFADisabledResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Disable an MFA method (a verified one needs a current code)",
    )
    def disable_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> Dict[str, bool]:
        """POST /v1/user/mfa/{id}/disable — stop using a method. A verified
        method needs a current TOTP or recovery code."""
        self._require_code_if_verified(mfa_method_id, body)
        self._set_state(mfa_method_id, is_enabled=False, is_primary=False)
        return {"disabled": True}

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/delete",
        step_up=True,
        input_model=MFACodeRequest,
        response_class=Response,
        status_code=204,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Delete an MFA method (a verified one needs a current code)",
    )
    def delete_route(self, mfa_method_id: str, body: MFARouteBody = None) -> Response:
        """POST /v1/user/mfa/{id}/delete — remove a method and its recovery
        codes. A verified method needs a current TOTP or recovery code; an
        abandoned (unverified) enrolment deletes without one."""
        self._require_code_if_verified(mfa_method_id, body)
        self.recovery_codes.revoke_all(mfa_method_id)
        self.delete(id=mfa_method_id)
        return Response(status_code=204)

    def _require_recent_sign_in(self, action: str) -> None:
        """A stolen session must neither switch a factor off nor set one up:
        the account's only second factor, in a stranger's hands, locks its
        owner out."""
        require_recent_authentication(self.requester.id, action, self.model_registry)

    def _require_code_if_verified(self, mfa_method_id: str, body: MFARouteBody) -> None:
        method = self.get(id=mfa_method_id)
        if not method.verification:
            return
        # Disarming a working factor: a recent sign-in as well as its code.
        self._require_recent_sign_in("disable or delete a second factor")
        code = _code(body)
        if not code:
            raise HTTPException(
                status_code=403, detail="A current MFA code is required"
            )
        if not self.verify_code_or_recovery(mfa_method_id, code):
            raise HTTPException(status_code=403, detail="Invalid MFA code")

    def verify_code_or_recovery(self, mfa_method_id: str, code: str) -> bool:
        """Check ``code`` as a recovery code when it has that shape, else as
        the method's own code, so one wrong entry is one lockout failure."""
        recovery = code.strip().upper()
        if _RECOVERY_CODE_SHAPE.fullmatch(recovery):
            return self.recovery_codes.verify_recovery_code(
                multifactor_method_id=mfa_method_id, code=recovery
            )
        return self.verify_mfa_code(method_id=mfa_method_id, code=code)

    def login_methods(self, **only: Any) -> List[MultifactorMethodModel]:
        """The caller's methods that can complete a login: enabled and
        proven by a first correct code; with ``only``, those it matches."""
        return self.list(
            user_id=self.requester.id, is_enabled=True, verification=True, **only
        )

    def _set_state(self, mfa_method_id: str, **properties: Any) -> None:
        """Write server-owned method state (verification, is_enabled): never
        client-updatable, so it bypasses the Update body, not the hooks on
        ``update``: the audit log records it as any other change.
        ``last_used`` is bookkeeping, written with ``touch``."""

        def write(id: str, **new_properties: Any) -> Any:
            return self.DB.update(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=id,
                new_properties=new_properties,
            )

        call_with_hooks(self, "update", (), {"id": mfa_method_id, **properties}, write)

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] = None,
        target_team_id: Optional[str] = None,
        model_registry: Any = None,
    ) -> None:
        """Initialize MultifactorMethodManager.

        Args:
            requester_id: ID of the user making the request
            target_id: ID of the target entity for operations
            target_team_id: ID of the target team
            model_registry: Model registry for dynamic model handling (required)
        """
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
        )

    recovery_codes = child_manager(lambda: MultifactorRecoveryCodeManager)

    def create_validation(self, entity):
        """Validate MFA method creation"""
        # Check if user exists (Keep proper layer separation, leveraging UserManager permissions logic)
        if entity.user_id:
            try:
                UserManager(
                    requester_id=self.requester.id,
                    model_registry=self.model_registry,
                ).get(id=entity.user_id)
            except Exception as e:
                logger.error(f"Error validating user existence: {e}")
                raise HTTPException(status_code=404, detail="User not found")

        # For TOTP methods, ensure required fields are present
        if entity.method_type == MultifactorMethodType.TOTP:
            if not entity.totp_secret:
                # Generate a secret if not provided. The ``create``
                # method has already refused any non-ROOT client-supplied
                # value (M-4) so by this point ``entity.totp_secret`` is
                # either empty (the common path) or a ROOT-vetted seed.
                entity.totp_secret = self.generate_totp_secret()
            # H-1 — encrypt at rest before the row hits the DB. The seed
            # round-trips through `decrypt_totp_secret` at verification.
            entity.totp_secret = encrypt_totp_secret(entity.totp_secret)

        # Check if setting as primary - only one primary allowed per user
        if entity.is_primary and entity.user_id:
            existing_primary = self.list(
                user_id=entity.user_id,
                is_primary=True,
                is_enabled=True,
            )
            if existing_primary:
                # Remove primary flag from existing methods using the manager
                for method in existing_primary:
                    method_id = (
                        method.get("id") if isinstance(method, dict) else method.id
                    )
                    # Use the manager's update method instead of direct DB access
                    self.update(method_id, is_primary=False)

    def create(self, **kwargs):
        """Create new MFA method.

        M-4 — refuse a client-supplied ``totp_secret``. The seed is
        server-generated in ``create_validation``; accepting a value
        here would let a compromised UI (or future router-config drift
        that re-allows ``totp_secret`` on the Create schema) inject a
        backdoored secret onto a victim's account. ROOT may pass a
        seed for migration tooling; encryption-at-rest is performed
        downstream in ``create_validation``.

        It needs a recent sign-in, except as a new account is made.
        """
        if not self.signing_up:
            self._require_recent_sign_in("set up a second factor")
        from zephyrex.database.StaticPermissions import is_root_id

        if (
            "totp_secret" in kwargs
            and kwargs["totp_secret"]
            and not is_root_id(self.requester.id)
        ):
            raise field_error(
                ("body", "totp_secret"),
                "totp_secret is server-generated; client-supplied "
                "values are refused",
            )
        if _undelivered(kwargs.get("method_type"), self.model_registry):
            # Nothing here can send this kind of code (SMS never, email
            # without the email extension): an enrolled method could never
            # be verified, and would stand as a factor that proves nothing.
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{kwargs['method_type']} second factors are not available: "
                    "no code sender is configured. Enrol an authenticator app "
                    f"(method_type={MultifactorMethodType.TOTP!r})"
                ),
            )
        if kwargs.get("method_type") == MultifactorMethodType.EMAIL and kwargs.get(
            "identifier"
        ):
            kwargs["identifier"] = _email_address(kwargs["identifier"])
        if not is_root_id(self.requester.id):
            # Bound to the caller; a different user_id is refused (403) by
            # the _CALLER_OWNED_FIELDS check.
            kwargs["user_id"] = kwargs.get("user_id") or self.requester.id
            if kwargs.get("method_type") == MultifactorMethodType.EMAIL:
                self._refuse_more_unproven()
        return super().create(**kwargs)

    def _refuse_more_unproven(self) -> None:
        waiting = self.list(
            user_id=self.requester.id,
            method_type=MultifactorMethodType.EMAIL,
            verification=False,
        )
        if len(waiting) >= MAX_UNPROVEN_EMAIL_METHODS:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{len(waiting)} email methods are waiting for their first "
                    "code: verify or delete one before adding another"
                ),
            )

    def update(self, id: str, **kwargs):
        """Update MFA method.

        M-4 — refuse a client-supplied ``totp_secret`` rotation. To
        rotate a TOTP seed the user deletes the existing method and
        creates a new one (or ROOT performs the migration).
        """
        from zephyrex.database.StaticPermissions import is_root_id

        if "totp_secret" in kwargs and kwargs["totp_secret"]:
            if not is_root_id(self.requester.id):
                raise field_error(
                    ("body", "totp_secret"),
                    "totp_secret cannot be rotated via update; delete "
                    "the method and create a new one",
                )
            kwargs["totp_secret"] = encrypt_totp_secret(kwargs["totp_secret"])
        if kwargs.get("identifier") is not None:
            # A code proves the address it was sent to: moving the method to
            # another would carry that proof (or a code already sent) along.
            method = self.get(id=id)
            if (
                method.method_type == MultifactorMethodType.EMAIL
                and kwargs["identifier"] != method.identifier
            ):
                raise field_error(
                    ("body", "identifier"),
                    "an email method's address cannot be changed; enrol a new "
                    "method and delete this one",
                )
        return super().update(id, **kwargs)

    def generate_totp_secret(self) -> str:
        """Generate a secure TOTP secret"""
        # Generate 32 random bytes and encode as base32
        secret_bytes = secrets.token_bytes(32)
        import base64

        return base64.b32encode(secret_bytes).decode("utf-8")

    # TTL must comfortably exceed the 60s drift window pyotp's
    # ``valid_window=1`` accepts so a code that has just been used can't be
    # replayed within the same window.
    _TOTP_REPLAY_TTL_SECONDS: ClassVar[int] = 120

    @classmethod
    def _replay_key(cls, secret_fingerprint: str, code: str) -> str:
        return f"mfa-totp:{secret_fingerprint}:{code}"

    @classmethod
    def _claim_totp(cls, secret_fingerprint: str, code: str) -> bool:
        """Record a (secret, code) pair as used; False when it already was.

        One atomic compare-and-set on the shared :class:`ReplayCache`, so of
        concurrent submissions of one code exactly one wins (#280): a check
        followed by a separate mark let every racer through. Multi-worker
        deployments install a Valkey/Postgres-backed cache for a consistent
        view; the in-memory default is atomic within one process.
        """
        from zephyrex.lib.ReplayCache import get_replay_cache

        return get_replay_cache().mark_if_unused(
            cls._replay_key(secret_fingerprint, code),
            ttl_seconds=cls._TOTP_REPLAY_TTL_SECONDS,
        )

    def verify_totp_code(
        self,
        secret: str,
        code: str,
        algorithm: str = "SHA1",
        digits: int = 6,
        period: int = 30,
    ) -> bool:
        """Verify a TOTP code against a secret.

        Replay-protected: a code that has already been accepted for the
        same secret within the current window is rejected on subsequent
        attempts. Drift tolerance is one 30-second window (60s total).
        """
        try:
            import pyotp

            totp = pyotp.TOTP(
                secret, digest=_totp_digest(algorithm), digits=digits, interval=period
            )
            if not totp.verify(code, valid_window=1):
                return False

            # Replay check: same (secret, code) pair must not be re-used.
            # We key on a SHA-256 fingerprint of the secret so the raw
            # secret is never stored in the replay cache.
            import hashlib

            fingerprint = hashlib.sha256(secret.encode()).hexdigest()
            return self._claim_totp(fingerprint, code)
        except Exception as e:
            logger.error(f"Error verifying TOTP code: {e}")
            return False

    def send_mfa_code(self, method_id: str) -> Dict[str, str]:
        """Send MFA code for email/SMS methods"""
        method = self.get(id=method_id)

        if method.method_type == MultifactorMethodType.EMAIL:
            return self._send_email_code(method)
        elif method.method_type == MultifactorMethodType.SMS:
            return self._send_sms_code(method)
        else:
            raise HTTPException(
                status_code=400,
                detail="Code sending not supported for this method type",
            )

    def _send_email_code(self, method: MultifactorMethodModel) -> Dict[str, str]:
        """Email a fresh code to ``method``'s address; it replaces any sent
        before. The mail goes out in the background, so this answers before
        it is delivered; a failed send is logged by the email extension."""
        if not method.is_enabled:
            raise HTTPException(status_code=409, detail="MFA method is disabled")
        if not method.identifier or not email_codes_available(self.model_registry):
            raise HTTPException(status_code=503, detail="Email codes are not available")
        allowed = within_limit(
            f"mfa-email-code:{method.user_id}",
            EMAIL_CODE_SENDS,
            EMAIL_CODE_SEND_WINDOW_SECONDS,
            fail_closed=True,
        )
        if allowed and not method.verification:
            allowed = within_limit(
                f"mfa-email-address:{_mailbox(method.identifier)}",
                UNPROVEN_ADDRESS_SENDS,
                UNPROVEN_ADDRESS_WINDOW_SECONDS,
                fail_closed=True,
            )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many codes requested. Please wait before trying again.",
            )
        from zephyrex.extensions.email.EXT_EMail import EXT_EMail

        code, minutes = issue_email_code(self.model_registry, str(method.id))
        EXT_EMail.queue_email(
            method.identifier,
            f"Your {env('APP_NAME')} code",
            f"Your code is {code}. It works once and expires in {minutes} "
            "minutes.\n\nIf you did not ask for it, someone may know your "
            "password: do not share the code, and change your password.",
        )
        return {"status": "accepted"}

    def _send_sms_code(self, method: MultifactorMethodModel) -> Dict[str, str]:
        """Send MFA code via SMS"""
        # Implementation would integrate with SMS provider
        raise HTTPException(status_code=501, detail="SMS MFA not yet implemented")

    def verify_mfa_code(self, method_id: str, code: str) -> bool:
        """Verify MFA code for any method type"""
        method = self.get(id=method_id)
        requester = self.optional_requester
        actor_key = str(requester.id) if requester and requester.id else None

        if not method or not method.is_enabled:
            if actor_key:
                _MFA_VERIFY_LOCKOUT.record_failure(actor_key, "mfa_verify")
            return False

        if not method.verification:
            self._require_recent_sign_in("set up a second factor")

        if method.method_type == MultifactorMethodType.TOTP:
            # H-1 — secret is Fernet-encrypted at rest; decrypt for the
            # verification math, never re-store the cleartext. A TOTP method
            # without a secret can never verify.
            ok = (
                self.verify_totp_code(
                    decrypt_totp_secret(method.totp_secret),
                    code,
                    method.totp_algorithm,
                    method.totp_digits,
                    method.totp_period,
                )
                if method.totp_secret
                else False
            )
        elif method.method_type == MultifactorMethodType.EMAIL:
            ok = redeem_email_code(self.model_registry, method_id, code)
        else:
            # Nothing sends an SMS code, so there is none to check.
            raise HTTPException(
                status_code=501,
                detail="Code verification for this method type not yet implemented",
            )

        if actor_key:
            if ok:
                _MFA_VERIFY_LOCKOUT.clear(actor_key, "mfa_verify")
            else:
                _MFA_VERIFY_LOCKOUT.record_failure(actor_key, "mfa_verify")
        if ok:
            # The first correct code completes enrolment, an edit; every
            # correct code is a use, bookkeeping that makes no new version.
            if not method.verification:
                self._set_state(method_id, verification=True)
            self.DB.touch(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                id=method_id,
                values={"last_used": datetime.now(timezone.utc)},
            )
        return ok


class MultifactorEmailCodeModel(
    ApplicationModel,
    UpdateMixinModel,
    MultifactorMethodModel.Reference,
    metaclass=ModelMeta,
):
    """A code emailed to an MFA method. Server-only: read and written as
    ROOT, never routed."""

    # Keyed with the server's secret: six digits under a plain hash would be
    # found by trying them all.
    code_fingerprint: Optional[str] = Field(
        None, exclude=True, description="HMAC of the method and code (write-only)"
    )
    expires_at: datetime = Field(..., description="When it stops being redeemable")
    used_at: Optional[datetime] = Field(
        None, description="When it was spent, or replaced by a newer code"
    )
    tries: int = Field(0, description="Guesses made at it")

    table_comment: ClassVar[str] = "Codes emailed to MFA methods, single use"

    class Create(BaseModel, MultifactorMethodModel.Reference.ID):
        code_fingerprint: str
        expires_at: datetime

    class Update(BaseModel):
        pass

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        MultifactorMethodModel.Reference.ID.Search,
    ):
        used_at: Optional[DateSearchModel] = None


register_lapsed_rows(MultifactorEmailCodeModel)


def _email_code_fingerprint(method_id: str, code: str) -> str:
    return OneTimeTokenMixin.fingerprint(f"mfa-email:{method_id}:{code}")


def _unspent_email_codes(
    model_registry: Any, method_id: str
) -> List[MultifactorEmailCodeModel]:
    CodeDB = MultifactorEmailCodeModel.DB(model_registry.DB.manager.Base)
    found: List[MultifactorEmailCodeModel] = CodeDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[
            CodeDB.multifactor_method_id == method_id,
            CodeDB.used_at.is_(None),
            CodeDB.deleted_at.is_(None),
        ],
        return_type="dto",
        override_dto=MultifactorEmailCodeModel,
    )
    return found


def _spend_email_code(model_registry: Any, code_id: str) -> bool:
    """Mark a code spent; whether this call is the one that did. Stored
    naive, as its other times are."""
    return claim_once(
        model_registry,
        MultifactorEmailCodeModel.DB(model_registry.DB.manager.Base),
        code_id,
        "used_at",
        utc_now().replace(tzinfo=None),
    )


def _take_try(model_registry: Any, code_id: str) -> bool:
    """Count one guess at an unspent code; False once it has had them all.
    Counted before the guess is compared, on the code's own row, so guesses
    made at once, or on different workers, share one allowance."""
    table: Any = MultifactorEmailCodeModel.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        taken: int = session.execute(
            update(table)
            .where(
                table.id == code_id,
                table.used_at.is_(None),
                table.deleted_at.is_(None),
                table.tries < EMAIL_CODE_TRIES,
            )
            .values(tries=table.tries + 1)
        ).rowcount
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return taken == 1


def issue_email_code(model_registry: Any, method_id: str) -> Tuple[str, int]:
    """A new code for ``method_id`` and the minutes it lasts. Codes issued
    to the method before it stop working."""
    sweep_if_due(model_registry)
    for earlier in _unspent_email_codes(model_registry, method_id):
        _spend_email_code(model_registry, earlier.id)
    minutes = int(env("MFA_EMAIL_CODE_TTL_MINUTES") or 10)
    code = f"{secrets.randbelow(10**EMAIL_CODE_DIGITS):0{EMAIL_CODE_DIGITS}d}"
    MultifactorEmailCodeModel.DB(model_registry.DB.manager.Base).create(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        multifactor_method_id=method_id,
        code_fingerprint=_email_code_fingerprint(method_id, code),
        expires_at=utc_now() + timedelta(minutes=minutes),
    )
    return code, minutes


def redeem_email_code(model_registry: Any, method_id: str, code: str) -> bool:
    """Whether ``code`` is ``method_id``'s current one, spending it: of
    concurrent submissions of one code exactly one is told yes."""
    submitted = _email_code_fingerprint(method_id, code.strip())
    now = utc_now()
    return any(
        ensure_utc(issued.expires_at) > now
        and _take_try(model_registry, issued.id)
        and hmac.compare_digest(issued.code_fingerprint or "", submitted)
        and _spend_email_code(model_registry, issued.id)
        for issued in _unspent_email_codes(model_registry, method_id)
    )


class MultifactorEmailCodeManager(AbstractBLLManager, RouterMixin):
    """Sends a login's second-factor code, before there is a session."""

    _model = MultifactorEmailCodeModel

    prefix: ClassVar[Optional[str]] = "/v1/user/mfa/email"
    tags: ClassVar[Optional[List[str]]] = ["Multi-Factor Authentication"]
    auth_type: ClassVar[AuthType] = AuthType.NONE
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    @custom_route(
        method="POST",
        path="/challenge",
        input_model=MFALoginCodeRequest,
        output_model=MFACodeSentResponse,
        authentication_type="none",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Email the code that answers an MFA login challenge",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def send_login_code_route(self, body: MFALoginCodeRequest) -> Dict[str, str]:
        """POST /v1/user/mfa/email/challenge — the challenge token stands in
        for the session: it proves the first factor. The code is redeemed
        with it at /v1/user/authorize/mfa."""
        try:
            claims = read_single_use_token(
                body.challenge_token, audience=MFA_CHALLENGE_AUDIENCE
            )
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=401, detail="Invalid or expired MFA challenge"
            ) from None
        methods = MultifactorMethodManager(
            requester_id=str(claims["sub"]), model_registry=self.model_registry
        )
        for method in methods.login_methods(id=body.method_id):
            if method.method_type == MultifactorMethodType.EMAIL:
                return methods.send_mfa_code(method.id)
        raise HTTPException(
            status_code=401, detail="No such email method for this account"
        )


class MultifactorRecoveryCodeModel(
    ApplicationModel,
    UpdateMixinModel,
    MultifactorMethodModel.Reference,
    metaclass=ModelMeta,
):
    # Write-only: recovery codes are low-entropy; their hashes never leave.
    # Optional because responses never carry them (see api_key).
    code_hash: Optional[str] = Field(
        None, exclude=True, description="Hashed recovery code (write-only)"
    )
    code_salt: Optional[str] = Field(
        None, exclude=True, description="Salt for the recovery code (write-only)"
    )
    is_used: bool = Field(False, description="Whether this recovery code has been used")
    used_at: Optional[datetime] = Field(
        None, description="When this recovery code was used"
    )
    created_ip: Optional[str] = Field(
        None, description="IP address where code was created"
    )

    class Create(BaseModel, MultifactorMethodModel.Reference.ID):
        created_ip: Optional[str] = Field(
            None, description="IP address where code was created"
        )
        code_hash: str = Field(..., description="Hashed recovery code")
        code_salt: str = Field(
            ..., description="Salt used for hashing the recovery code"
        )

    class Update(BaseModel):
        is_used: Optional[bool] = Field(
            None, description="Whether this recovery code has been used"
        )
        used_at: Optional[datetime] = Field(
            None, description="When this recovery code was used"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        MultifactorMethodModel.Reference.ID.Search,
    ):
        is_used: Optional[bool] = None
        created_ip: Optional[StringSearchModel] = None
        used_at: Optional[DateSearchModel] = None


class MultifactorRecoveryCodeManager(AbstractBLLManager):
    _model = MultifactorRecoveryCodeModel

    # RouterMixin configuration
    prefix: ClassVar[Optional[str]] = "/v1/user/mfa/recovery"
    tags: ClassVar[Optional[List[str]]] = ["Multi-Factor Authentication"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] = None,
        target_team_id: Optional[str] = None,
        model_registry: Any = None,
    ) -> None:
        """Initialize MultifactorRecoveryCodeManager.

        Args:
            requester_id: ID of the user making the request
            target_id: ID of the target entity for operations
            target_team_id: ID of the target team
            model_registry: Model registry for dynamic model handling (required)
        """
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
        )

    def generate_recovery_codes(
        self, multifactor_method_id: str, count: int = 10
    ) -> List[str]:
        """Generate recovery codes for an MFA method.

        Format: ``XXXXX-XXXXX`` (10 alphanumeric chars + dash). 36^10 ≈
        3.7×10^15 combinations — well beyond brute-force given the MFA
        attempt rate-limit at the verify path.
        """
        # A new set replaces the old one: codes the user may have lost track
        # of (or leaked) stop working.
        self.revoke_all(multifactor_method_id)
        codes = []

        for _ in range(count):
            code = "-".join(
                "".join(
                    secrets.choice(_RECOVERY_CODE_ALPHABET)
                    for _ in range(_RECOVERY_CODE_GROUP_LENGTH)
                )
                for _ in range(_RECOVERY_CODE_GROUPS)
            )
            codes.append(code)

            # Hash and store the code. L-5 — pin rounds via the framework
            # constant so cost stays consistent across releases.
            from zephyrex.logic.BLL_Auth import _BCRYPT_ROUNDS as _ROUNDS

            salt = bcrypt.gensalt(rounds=_ROUNDS)
            code_hash = bcrypt.hashpw(code.encode(), salt).decode()

            self.create(
                multifactor_method_id=multifactor_method_id,
                code_hash=code_hash,
                code_salt=salt.decode(),
                is_used=False,
                created_ip=None,  # Could be populated from request context
            )

        return codes

    def revoke_all(self, multifactor_method_id: str) -> None:
        """Retire every unused recovery code of a method."""
        for recovery_code in self.list(
            multifactor_method_id=multifactor_method_id, is_used=False
        ):
            self.update(
                recovery_code.id, is_used=True, used_at=datetime.now(timezone.utc)
            )

    def verify_recovery_code(self, multifactor_method_id: str, code: str) -> bool:
        """Verify and mark a recovery code as used"""
        requester = self.optional_requester
        actor_key = str(requester.id) if requester and requester.id else None
        # Get all unused recovery codes for this MFA method
        recovery_codes = self.list(
            multifactor_method_id=multifactor_method_id,
            is_used=False,
        )

        for recovery_code in recovery_codes:
            if recovery_code.code_hash and bcrypt.checkpw(
                code.encode(), recovery_code.code_hash.encode()
            ):
                self.update(
                    recovery_code.id,
                    is_used=True,
                    used_at=datetime.now(timezone.utc),
                )
                if actor_key:
                    _MFA_VERIFY_LOCKOUT.clear(actor_key, "mfa_verify")
                return True

        if actor_key:
            _MFA_VERIFY_LOCKOUT.record_failure(actor_key, "mfa_verify")
        return False


# TOTP secret validation hook function
def totp_secret_validation_hook(context: HookContext) -> None:
    """Ensure TOTP secrets are properly generated and validated."""
    kwargs = context.kwargs

    # If this is creating a TOTP method, ensure security requirements
    if kwargs.get("method_type") == MultifactorMethodType.TOTP:
        # Validate TOTP parameters
        totp_digits = kwargs.get("totp_digits", 6)
        totp_period = kwargs.get("totp_period", 30)

        if totp_digits not in [6, 8]:
            logger.warning(f"Invalid TOTP digits: {totp_digits}, forcing to 6")
            context.kwargs["totp_digits"] = 6

        if totp_period not in [15, 30, 60]:
            logger.warning(f"Invalid TOTP period: {totp_period}, forcing to 30")
            context.kwargs["totp_period"] = 30

        # Log TOTP method creation for security audit
        logger.info(
            f"TOTP method being created for user {kwargs.get('user_id', 'unknown')}"
        )


# Apply security and audit hooks to MFA manager classes
# Class-level hooks apply to ALL methods of these managers

# Apply hooks to MultifactorMethodManager
hook_bll(MultifactorMethodManager, timing=HookTiming.BEFORE, priority=1)(
    security_validation_hook
)
hook_bll(MultifactorMethodManager, timing=HookTiming.BEFORE, priority=5)(
    audit_mfa_operations
)
hook_bll(MultifactorMethodManager, timing=HookTiming.AFTER, priority=95)(
    audit_mfa_operations
)
hook_bll(MultifactorMethodManager, timing=HookTiming.BEFORE, priority=10)(
    mfa_rate_limiting_hook
)

# Apply hooks to MultifactorRecoveryCodeManager
hook_bll(MultifactorRecoveryCodeManager, timing=HookTiming.BEFORE, priority=1)(
    security_validation_hook
)
hook_bll(MultifactorRecoveryCodeManager, timing=HookTiming.BEFORE, priority=5)(
    audit_mfa_operations
)
hook_bll(MultifactorRecoveryCodeManager, timing=HookTiming.AFTER, priority=95)(
    audit_mfa_operations
)
hook_bll(MultifactorRecoveryCodeManager, timing=HookTiming.BEFORE, priority=10)(
    mfa_rate_limiting_hook
)

# Apply specific hook for TOTP secret generation
hook_bll(MultifactorMethodManager.create, timing=HookTiming.BEFORE, priority=15)(
    totp_secret_validation_hook
)


# Link the model to its manager so the registry generates its router. Without
# this, generate_routers_from_model_registry skips the model and NONE of the MFA
# routes mount (CRUD or the custom_routes action verbs) — the root of #241.
MultifactorMethodModel.Manager = MultifactorMethodManager
MultifactorEmailCodeModel.Manager = MultifactorEmailCodeManager


# Password login consults these to demand and check a second factor. Both run
# as the user logging in, so the verification lockout keys on them. The source
# table is process-global, so each checks that this app bound auth_mfa.
def _login_methods(user_id: str, model_registry: Any) -> List[Dict[str, str]]:
    if not model_registry.is_model_bound(MultifactorMethodModel):
        return []
    manager = MultifactorMethodManager(
        requester_id=user_id, model_registry=model_registry
    )
    return [
        {"id": method.id, "method_type": method.method_type}
        for method in manager.login_methods()
    ]


def _verify_login_code(user_id: str, code: str, model_registry: Any) -> bool:
    if not model_registry.is_model_bound(MultifactorMethodModel):
        return False
    manager = MultifactorMethodManager(
        requester_id=user_id, model_registry=model_registry
    )
    return any(
        manager.verify_code_or_recovery(method.id, code)
        for method in manager.login_methods()
    )


register_mfa_source(
    "auth_mfa",
    MFAMethodSource(login_methods=_login_methods, verify_login_code=_verify_login_code),
)


def _enrol_new_account(
    event: str, user_id: Optional[str], ip_address: Optional[str], model_registry: Any
) -> None:
    """Give a new account its authenticator-app method (SFO #121), not set up
    yet: it asks for nothing at login until a first correct code proves it."""
    if event != "register" or user_id is None:
        return
    if not model_registry.is_model_bound(MultifactorMethodModel):
        return
    methods = MultifactorMethodManager(
        requester_id=user_id, model_registry=model_registry
    )
    methods.signing_up = True
    methods.create(method_type=MultifactorMethodType.TOTP)


def _registration_answer(user_id: str, model_registry: Any) -> Optional[Dict[str, Any]]:
    """The new account's authenticator-app setup, so a sign-up form can show
    the QR code at once."""
    if not model_registry.is_model_bound(MultifactorMethodModel):
        return None
    manager = MultifactorMethodManager(
        requester_id=user_id, model_registry=model_registry
    )
    pending = manager.list(
        user_id=user_id, method_type=MultifactorMethodType.TOTP, verification=False
    )
    if not pending:
        return None
    method = pending[0]
    account = manager.requester.email or user_id
    return {
        "method_id": method.id,
        "method_type": method.method_type,
        **_provisioning(method, account),
    }


register_auth_observer("auth_mfa", _enrol_new_account)
register_registration_extra("mfa", _registration_answer)


# A deleted account's MFA methods go with it, secrets wiped, and their
# recovery codes with them; a merge drops the absorbed account's.
register_authenticator(
    "auth_mfa",
    MultifactorMethodModel,
    secrets=("totp_secret", "identifier"),
    dependents=(
        (
            MultifactorRecoveryCodeModel,
            "multifactor_method_id",
            # NOT NULL columns: wiped to "", which no bcrypt check matches.
            (("code_hash", ""), ("code_salt", "")),
        ),
        (
            MultifactorEmailCodeModel,
            "multifactor_method_id",
            ("code_fingerprint",),
        ),
    ),
)

# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import re
import secrets
import string
from datetime import datetime, timezone
from typing import Any, Callable, ClassVar, Dict, List, Optional, Union

import bcrypt
from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from zephyrex.extensions.IdentityLink import register_authenticator
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env, env_is_set
from zephyrex.lib.InboundSecurity import LockoutPolicy, LockoutTracker
from zephyrex.lib.Logging import logger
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
from zephyrex.logic.BLL_Auth import (
    MFAMethodSource,
    UserManager,
    UserModel,
    register_mfa_source,
)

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
        raise HTTPException(
            status_code=400, detail=f"Unsupported TOTP algorithm {algorithm}"
        )
    return digest  # type: ignore[no-any-return]


def totp_issuer_name() -> str:
    """The issuer an authenticator app files a TOTP seed under:
    MFA_ISSUER_NAME where the operator set one, else the app's APP_NAME."""
    if env_is_set("MFA_ISSUER_NAME"):
        return str(env("MFA_ISSUER_NAME")).strip()
    return str(env("APP_NAME"))


# MFA method type constants
class MultifactorMethodType:
    TOTP = "totp"
    EMAIL = "email"
    SMS = "sms"


# Method types the model names but nothing yet delivers a code for: refused
# at enrolment until a sender exists.
UNDELIVERED_METHOD_TYPES = frozenset(
    {MultifactorMethodType.EMAIL, MultifactorMethodType.SMS}
)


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
        summary="Verify an MFA code",
    )
    def verify_mfa_code_route(
        self, mfa_method_id: str, body: MFARouteBody = None
    ) -> Dict[str, bool]:
        """POST /v1/user/mfa/{id}/verify — verify an MFA code."""
        code = _code(body)
        return {"verified": self.verify_mfa_code(method_id=mfa_method_id, code=code)}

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
        summary="otpauth:// URI and key for an unverified TOTP method",
    )
    def totp_provisioning_route(self, mfa_method_id: str) -> Dict[str, str]:
        """GET /v1/user/mfa/{id}/totp/provisioning — what an authenticator
        app needs to enrol. Available only until the method is verified;
        after that the seed is never readable again."""
        method = self.get(id=mfa_method_id)
        if method.method_type != MultifactorMethodType.TOTP:
            raise HTTPException(status_code=400, detail="Not a TOTP method")
        if method.verification:
            raise HTTPException(status_code=409, detail="Method is already enrolled")
        import pyotp

        # Unpadded base32: the Key URI format omits padding, and several
        # authenticator apps reject it; pyotp re-pads when verifying.
        secret = decrypt_totp_secret(method.totp_secret).rstrip("=")
        uri = pyotp.TOTP(
            secret,
            digest=_totp_digest(method.totp_algorithm),
            digits=method.totp_digits,
            interval=method.totp_period,
        ).provisioning_uri(
            name=self.requester.email or self.requester.id,
            issuer_name=totp_issuer_name(),
        )
        return {"provisioning_uri": uri, "secret": secret}

    @custom_route(
        method="POST",
        path="/{mfa_method_id}/disable",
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

    def _require_code_if_verified(self, mfa_method_id: str, body: MFARouteBody) -> None:
        method = self.get(id=mfa_method_id)
        if not method.verification:
            return
        # Disarming a working factor: a recent sign-in as well as its code.
        require_recent_authentication(
            self.requester.id, "disable or delete a second factor"
        )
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

    def login_methods(self) -> List[MultifactorMethodModel]:
        """The caller's methods that can complete a login: enabled and
        proven by a first correct code."""
        return self.list(user_id=self.requester.id, is_enabled=True, verification=True)

    def _set_state(self, mfa_method_id: str, **properties: Any) -> None:
        """Write server-owned method state (verification, is_enabled): never
        client-updatable, so it bypasses the Update body. ``last_used`` is
        bookkeeping, written with ``touch``."""
        self.DB.update(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            id=mfa_method_id,
            new_properties=properties,
        )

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
        self._recovery_codes = None

    @property
    def recovery_codes(self) -> "MultifactorRecoveryCodeManager":
        """Get the recovery codes manager for this MFA method manager."""
        if self._recovery_codes is None:
            self._recovery_codes = MultifactorRecoveryCodeManager(  # type: ignore[assignment]
                requester_id=self.requester.id,
                target_id=self.target_id,
                target_team_id=self.target_team_id,
                model_registry=self.model_registry,
            )
        return self._recovery_codes  # type: ignore[return-value]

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
        """
        from zephyrex.database.StaticPermissions import is_root_id

        if (
            "totp_secret" in kwargs
            and kwargs["totp_secret"]
            and not is_root_id(self.requester.id)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "totp_secret is server-generated; client-supplied "
                    "values are refused"
                ),
            )
        if kwargs.get("method_type") in UNDELIVERED_METHOD_TYPES:
            # Nothing sends an email or SMS code yet (send_mfa_code answers
            # 501): an enrolled method of either kind could never be
            # verified, and would stand as a factor that proves nothing.
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{kwargs['method_type']} second factors are not available: "
                    "no code sender is configured. Enrol an authenticator app "
                    f"(method_type={MultifactorMethodType.TOTP!r})"
                ),
            )
        if not is_root_id(self.requester.id):
            # Bound to the caller; a different user_id is refused (403) by
            # the _CALLER_OWNED_FIELDS check.
            kwargs["user_id"] = kwargs.get("user_id") or self.requester.id
        return super().create(**kwargs)

    def update(self, id: str, **kwargs):
        """Update MFA method.

        M-4 — refuse a client-supplied ``totp_secret`` rotation. To
        rotate a TOTP seed the user deletes the existing method and
        creates a new one (or ROOT performs the migration).
        """
        from zephyrex.database.StaticPermissions import is_root_id

        if "totp_secret" in kwargs and kwargs["totp_secret"]:
            if not is_root_id(self.requester.id):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "totp_secret cannot be rotated via update; delete "
                        "the method and create a new one"
                    ),
                )
            kwargs["totp_secret"] = encrypt_totp_secret(kwargs["totp_secret"])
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
        """Send MFA code via email"""
        # Implementation would integrate with email extension
        raise HTTPException(status_code=501, detail="Email MFA not yet implemented")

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
        else:
            # For email/SMS, this would verify against stored temporary codes
            # Implementation depends on how codes are stored and expire
            raise HTTPException(
                status_code=501,
                detail="Code verification for this method type not yet implemented",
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
    ),
)

# SPDX-License-Identifier: AGPL-3.0-or-later
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    ClassVar,
    Dict,
    List,
    Literal,
    Optional,
    Tuple,
    Type,
    Union,
    cast,
)

import bcrypt
from fastapi import HTTPException, Header, Request, Response, status
from fastapi.encoders import jsonable_encoder

from pydantic import Field, ValidationError, field_validator, model_validator

from sqlalchemy import func, or_
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
import jwt
from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env, extract_base_domain
from zephyrex.lib.InboundSecurity import (
    DEFAULT_AUTH_RATE_LIMIT,
    LockoutPolicy,
    LockoutTracker,
    parse_rate_spec,
    rate_limit,
    within_limit,
)
from zephyrex.lib.Logging import logger
from zephyrex.lib.Preconditions import check_route_record, expect_route_record
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.pydantic2.fastapi import (
    AuthType,
    RequestInfo,
    RouteType,
    RouterMixin,
    static_route,
)
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ImageMixinModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Auth._shared import (
    BaseModel,
    InvalidGrantError,
    PasswordlessGrantRegistry,
    _BCRYPT_ROUNDS,
    _DUMMY_BCRYPT_HASH,
    resolve_api_key_principal_slot,
    _invitation_hooks,
    lockout_slots,
    _metadata_hooks,
    _session_hooks,
    mfa_login_methods,
    notify_auth_event,
    refuse_internal_account,
    register_reauthentication_source,
    registration_extras,
    run_login_checks,
    verify_mfa_login_code,
)
from zephyrex.lib.SessionCookies import clear_session_cookies, set_session_cookies
from zephyrex.logic.BLL_Auth.password_policy import (
    PASSWORD_POLICY,
    PasswordPolicy,
    enforce_password_policy,
    password_matches,
)
from zephyrex.lib.SingleUseToken import (
    issue_single_use_token,
    read_single_use_token,
    redeem_single_use_token,
)
from zephyrex.lib.ValidationErrors import MISSING, field_error

# A compact JWT is three base64url segments joined by two ``.`` separators.
_JWT_SEPARATOR_COUNT = 2

# Login tokens, and the session cookie that carries them, live this long.
JWT_LIFETIME_HOURS = 24
_SECONDS_PER_HOUR = 3600
# Clock skew tolerated between token issuer and verifier.
JWT_LEEWAY_SECONDS = 30


def issue_browser_session(response: Response, token: str) -> None:
    """Set the session cookies for a login token (see lib.SessionCookies)."""
    set_session_cookies(response, token, JWT_LIFETIME_HOURS * _SECONDS_PER_HOUR)


# A reauthentication's MFA challenge names the session it renews.
REAUTHENTICATED_SESSION_CLAIM = "sid"


def reauthentication_refusal() -> HTTPException:
    """A wrong credential on reauthentication: 401 that keeps the session
    (and a browser's cookies, lib.SessionCookies): only this proof failed."""
    from zephyrex.lib.SessionCookies import INSUFFICIENT_USER_AUTHENTICATION

    return HTTPException(
        status_code=401,
        detail={"code": "reauthentication_failed", "message": "Invalid credentials"},
        headers={
            "WWW-Authenticate": (
                f'Bearer error="{INSUFFICIENT_USER_AUTHENTICATION}", '
                'error_description="The credential was not accepted"'
            )
        },
    )


# Password login for a user with a second factor yields this challenge,
# redeemed with a code at POST /v1/user/authorize/mfa.
MFA_CHALLENGE_AUDIENCE = "zephyrex:auth:mfa_challenge"
MFA_CHALLENGE_TTL_SECONDS = 300

# User fields only root may change (see UserManager.update).
ACCOUNT_STATE_FIELDS = frozenset({"active", "mfa_count"})

# Set only by a proof of the address (logic/BLL_Auth/email_verified.py).
EMAIL_VERIFIED_FIELD = "email_verified_at"

# The database's guarantee of one live account per email.
USERS_EMAIL_UNIQUE_INDEX = "uq_users_email_live"


USERNAME_MAY_NOT_CONTAIN = "@"


def _remember_for_managers(user_db: Any, row: Any) -> None:
    """Hand the requester row the auth dependency just read to the request's
    managers (RequestAuth), so none reads it again. A detached copy of its
    columns, like the row a manager reads for itself: the dependency's own
    row stays bound to the dependency's session, where a later commit could
    expire it."""
    from sqlalchemy import inspect as sa_inspect

    from zephyrex.logic.RequestAuth import remember_requester

    columns = {
        attr.key: getattr(row, attr.key)
        for attr in sa_inspect(user_db).mapper.column_attrs
    }
    remember_requester(str(columns["id"]), user_db(**columns))


def _stored_email(user_id: str, model_registry: Any) -> Optional[str]:
    """The email ``user_id``'s row holds now (None for none, or no row)."""
    UserDB = UserModel.DB(model_registry.DB.manager.Base)
    row = UserDB.get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=user_id,
        allow_nonexistent=True,
    )
    return None if row is None else row["email"]


def refuse_email_like_username(username: Optional[str]) -> None:
    """A username may not contain ``@``. Login matches email or username in
    one namespace, so a username shaped like an email nobody has registered
    yet would take it: its owner could not register, and signing in as it
    would reach the other account. ValueError (a 422) when it does."""
    if username and USERNAME_MAY_NOT_CONTAIN in username:
        raise ValueError("A username may not contain '@'")


# A language tag, BCP 47's common subset: language (2-3 letters), then an
# optional script (4 letters), region (2 letters or 3 digits) and variants
# (5-8 letters or digits, or a digit and 3 more). Extensions and private use
# are not taken.
LANGUAGE_TAG_MAX = 35
_LANGUAGE_TAG = re.compile(
    r"(?P<language>[A-Za-z]{2,3})"
    r"(?:-(?P<script>[A-Za-z]{4}))?"
    r"(?:-(?P<region>[A-Za-z]{2}|[0-9]{3}))?"
    r"(?P<variants>(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*)"
)


def normalize_language_tag(tag: Optional[str]) -> Optional[str]:
    """``tag`` in canonical case (``en``, ``zh-Hant-TW``, ``EN-ca`` →
    ``en-CA``), or None, which clears the language. ValueError (a 422) when
    it is not a well-formed tag of the common subset, or is over 35
    characters. A stored value is never re-checked: only what is written."""
    if tag is None:
        return None
    if len(tag) > LANGUAGE_TAG_MAX:
        raise ValueError(f"A language tag is at most {LANGUAGE_TAG_MAX} characters")
    match = _LANGUAGE_TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"Not a language tag (BCP 47, such as en or en-CA): {tag!r}")
    parts = [match["language"].lower()]
    if match["script"]:
        parts.append(match["script"].title())
    if match["region"]:
        parts.append(match["region"].upper())
    parts.extend(v.lower() for v in match["variants"].split("-") if v)
    return "-".join(parts)


class UserModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    ImageMixinModel.Optional,
    metaclass=ModelMeta,
):
    model_config = {"extra": "ignore", "populate_by_name": True}
    Manager: ClassVar[Type["UserManager"]] = None  # type: ignore[assignment]
    email: Optional[str] = Field(description="User's email address")
    username: Optional[str] = Field(description="User's username")
    display_name: Optional[str] = Field(description="User's display name")
    first_name: Optional[str] = Field(description="User's first name")
    last_name: Optional[str] = Field(description="User's last name")
    mfa_count: Optional[int] = Field(description="Number of MFA verifications required")
    active: Optional[bool] = Field(
        default=True, description="Whether the user is active"
    )
    timezone: Optional[str] = Field(description="User's timezone")
    language: Optional[str] = Field(description="User's language")
    email_verified_at: Optional[datetime] = Field(
        None,
        description=(
            "When the account's current email was last proved its owner's "
            "(single sign-on vouching for it, a magic link or a verify link "
            "to it); cleared when the email changes. Set only by such a proof"
        ),
    )

    # Database metadata for SQLAlchemy generation
    table_comment: ClassVar[str] = (
        "Core user accounts for authentication and identity management"
    )
    # One live account per email. The stored email is the normalized one
    # (UserManager._normalize_identifier), so the column itself is indexed;
    # migration users_email_unique_live creates it.
    table_indexes: ClassVar[Tuple[TableIndex, ...]] = (
        TableIndex(
            name=USERS_EMAIL_UNIQUE_INDEX,
            columns=("email",),
            unique=True,
            where="deleted_at IS NULL",
        ),
    )
    seed_data: ClassVar[List[Dict[str, Any]]] = [
        {
            "id": env("ROOT_ID"),
            "email": f"root@{extract_base_domain(env('APP_URI'))}",
            "timezone": "UTC",
            "language": "en",
        },
        {
            "id": env("SYSTEM_ID"),
            "email": f"system@{extract_base_domain(env('APP_URI'))}",
            "timezone": "UTC",
            "language": "en",
        },
        {
            "id": env("TEMPLATE_ID"),
            "email": f"template@{extract_base_domain(env('APP_URI'))}",
            "timezone": "UTC",
            "language": "en",
        },
    ]

    # Who may read a user record is decided by the users rule in
    # StaticPermissions.generate_permission_filter: themselves, users they
    # share a live team with, ROOT and SYSTEM everyone.

    @classmethod
    def user_has_admin_access(
        cls, user_id, id, db, db_manager=None, model_registry=None
    ):
        """Whether ``user_id`` may administer record ``id``: EDIT permission."""
        # Get Base from either model_registry or db_manager
        if model_registry:
            Base = model_registry.DB.manager.Base
        elif db_manager:
            Base = db_manager.Base
        else:
            raise ValueError("Either model_registry or db_manager is required")
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            check_permission,
            is_root_id,
        )

        # Root has admin access to everything
        if is_root_id(user_id):
            return True

        # Get the record to check creator and deletion rules
        record = None
        if isinstance(id, str):
            record = db.query(cls.DB(Base)).filter(cls.DB(Base).id == id).first()
            if record is None:
                return False

        # Check if the record was created by ROOT_ID - only ROOT_ID can access
        if hasattr(record, "created_by_user_id") and record.created_by_user_id == env(
            "ROOT_ID"
        ):
            return is_root_id(user_id)  # Only ROOT_ID can access

        # Check if the record was created by TEMPLATE_ID - only system users can modify
        if hasattr(record, "created_by_user_id") and record.created_by_user_id == env(
            "TEMPLATE_ID"
        ):
            return server_side(user_id)

        # For User model, only allow admin access to your own record
        if id == user_id:
            return True

        # Otherwise use permission system
        result, _ = check_permission(user_id, cls.DB, id, db, PermissionType.EDIT)
        return result == PermissionResult.GRANTED

    @classmethod
    def user_has_all_access(cls, user_id, id, db, db_manager=None, model_registry=None):
        """The User model's own rule for DELETE and SHARE on record ``id``."""
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            check_permission,
            is_root_id,
        )

        # ROOT_ID has all access
        if is_root_id(user_id):
            return True

        # Get the record
        user_record = None
        if isinstance(id, str):
            user_record = (
                db.query(cls.DB(db_manager.Base))
                .filter(cls.DB(db_manager.Base).id == id)
                .first()
            )
            if user_record is None:
                return False

        # Special checks for ROOT_ID created records
        if hasattr(
            user_record, "created_by_user_id"
        ) and user_record.created_by_user_id == env("ROOT_ID"):
            return is_root_id(user_id)

        # Check explicit permissions
        result, _ = check_permission(user_id, cls.DB, id, db, PermissionType.SHARE)
        return result == PermissionResult.GRANTED

    # Add a get method to support dictionary-like access for tests
    def get(self, field_name, default=None):
        """Dictionary-like accessor for attributes"""
        return getattr(self, field_name, default)

    class Create(BaseModel, ImageMixinModel.Optional):
        email: str = Field(..., description="User's email address")
        username: Optional[str] = Field(None, description="User's username")
        display_name: Optional[str] = Field(None, description="User's display name")
        first_name: Optional[str] = Field(None, description="User's first name")
        last_name: Optional[str] = Field(None, description="User's last name")
        password: Optional[str] = Field(None, description="User's password")
        timezone: Optional[str] = Field(None, description="User's timezone")
        language: Optional[str] = Field(None, description="User's language")

        @field_validator("language")
        @classmethod
        def validate_language(cls, value: Optional[str]) -> Optional[str]:
            return normalize_language_tag(value)

        invitation_code: Optional[str] = Field(None, description="invitation code")

        @model_validator(mode="after")
        def validate_email(self):
            try:
                from email_validator import EmailNotValidError
                from email_validator import validate_email as _validate_email

                _validate_email(self.email, check_deliverability=False)
            except EmailNotValidError as exc:
                raise ValueError(f"Invalid email format: {exc}") from exc
            refuse_email_like_username(self.username)
            return self

        invitation_id: Optional[str] = Field(
            None,
            description="Invitation ID for direct email invite acceptance during registration (scenario 3)",
        )

    class Update(BaseModel, ImageMixinModel.Optional):
        email: Optional[str] = Field(None, description="User's email address")
        username: Optional[str] = Field(None, description="User's username")

        @model_validator(mode="after")
        def validate_username(self):
            refuse_email_like_username(self.username)
            return self

        display_name: Optional[str] = Field(None, description="User's display name")
        first_name: Optional[str] = Field(None, description="User's first name")
        last_name: Optional[str] = Field(None, description="User's last name")
        mfa_count: Optional[int] = Field(
            None, description="Number of MFA verifications required"
        )
        active: Optional[bool] = Field(None, description="Whether the user is active")
        timezone: Optional[str] = Field(None, description="User's timezone")
        language: Optional[str] = Field(None, description="User's language")

        @field_validator("language")
        @classmethod
        def validate_language(cls, value: Optional[str]) -> Optional[str]:
            return normalize_language_tag(value)

        @model_validator(mode="after")
        def validate_email(self):
            if self.email is not None:
                try:
                    from email_validator import EmailNotValidError
                    from email_validator import validate_email as _validate_email

                    _validate_email(self.email, check_deliverability=False)
                except EmailNotValidError as exc:
                    raise ValueError(f"Invalid email format: {exc}") from exc
            return self

    class Search(ApplicationModel.Search, ImageMixinModel.Search):
        email: Optional[StringSearchModel] | None = None
        username: Optional[StringSearchModel] | None = None
        display_name: Optional[StringSearchModel] | None = None
        first_name: Optional[StringSearchModel] | None = None
        last_name: Optional[StringSearchModel] | None = None
        active: Optional[bool] | None = None
        timezone: Optional[str] | None = None
        language: Optional[str] | None = None


# The fields a registrant may send: UserModel.Create's, taken before any
# extension extends the model. Every other users column is the server's to
# write, and registration refuses it: account state only root may change
# (ACCOUNT_STATE_FIELDS) and the columns extensions add (the payment link).
REGISTRATION_FIELDS = frozenset(UserModel.Create.model_fields)


# What a deleted account is told is kept of it, per eraser: when it goes.
Retained = Union[datetime, Literal["forever"]]


class UserManager(AbstractBLLManager, RouterMixin):
    _model = UserModel
    _entity_label: ClassVar[Optional[str]] = "User"

    # RouterMixin configuration
    prefix: ClassVar[Optional[str]] = "/v1/user"
    tags: ClassVar[Optional[List[str]]] = ["User Management"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []
    route_auth_overrides: ClassVar[Dict[RouteType, AuthType]] = {}
    factory_params: ClassVar[List[str]] = ["target_id"]
    auth_dependency: ClassVar[Optional[str]] = "get_auth_user"
    custom_routes: ClassVar[List[Dict[str, Any]]] = [
        {
            "path": "/authorize",
            "method": "post",
            "function": "login",
            "auth_type": AuthType.NONE,
            "is_static": True,
            "summary": "Login with credentials",
            "description": """
            Authenticates a user using their credentials and returns a JWT token.
            
            The endpoint accepts credentials via the Authorization header using Basic auth
            format (base64 encoded email:password) or through the request body.
            
            If successful, returns user information including teams and a JWT token
            for authentication in subsequent requests.
            """,
            "response_model": "Dict[str, Any]",
            "status_code": 200,
            "responses": {
                200: {
                    "description": "Authentication successful",
                    "content": {
                        "application/json": {
                            "example": {
                                "id": "u1s2e3r4-5678-90ab-cdef-123456789012",
                                "email": "user@example.com",
                                "first_name": "John",
                                "last_name": "Doe",
                                "display_name": "John Doe",
                                "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
                                "teams": [
                                    {
                                        "id": "t1e2a3m4-5678-90ab-cdef-123456789012",
                                        "name": "Marketing Team",
                                        "description": "Team responsible for marketing activities",
                                        "role_id": "r1o2l3e4-5678-90ab-cdef-123456789012",
                                        "role_name": "admin",
                                    }
                                ],
                                "detail": "https://example.com?token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
                            }
                        }
                    },
                },
                401: {"description": "Invalid credentials"},
                429: {"description": "Too many failed login attempts"},
            },
        },
        {
            "path": "/authorize/mfa",
            "method": "post",
            "function": "login_mfa",
            "auth_type": AuthType.NONE,
            "is_static": True,
            "summary": "Complete an MFA login",
            "description": """
            For a user with a verified second factor, POST /authorize returns
            {mfa_required: true, challenge_token, methods} and no session.
            Posting {challenge_token, code} here, with a current TOTP, emailed
            or recovery code, returns the normal login response. The challenge
            expires after five minutes and is spent by a correct code.
            """,
            "response_model": "Dict[str, Any]",
            "status_code": 200,
            "responses": {
                401: {"description": "Invalid code or challenge"},
                429: {"description": "Too many verification attempts"},
            },
        },
        {
            "path": "/reauthenticate",
            "method": "post",
            "function": "reauthenticate",
            # The method authenticates the presented token itself: it is
            # that token's session that is renewed.
            "auth_type": AuthType.NONE,
            "is_static": True,
            "summary": "Prove the password again inside the current session",
            "description": """
            For step-up (401 step_up_required). Posting {password} with the
            current session's token renews that same session with a fresh
            sign-in time and answers as a login does. A user with a second
            factor gets {mfa_required, challenge_token, methods}, answered
            at /authorize/mfa, which then renews this session. A wrong
            password is a 401 that leaves the session signed in.
            """,
            "response_model": "Dict[str, Any]",
            "status_code": 200,
            "responses": {
                400: {"description": "Presented an API key, not a session"},
                401: {"description": "Wrong password, or the session is gone"},
                429: {"description": "Too many failed attempts"},
            },
        },
        {
            "path": "/logout",
            "method": "post",
            "function": "logout",
            # The method authenticates the presented token itself: the
            # token, not a resolved requester, is what logout ends.
            "auth_type": AuthType.NONE,
            "is_static": True,
            "summary": "End the current session",
            "description": "Revokes the session the presented JWT belongs to.",
            "status_code": 204,
        },
        {
            "path": "",
            "method": "get",
            "function": "get_current_user",
            "summary": "Get current user",
            "description": "Retrieves the current user's profile based on JWT token.",
            "response_model": "UserModel.ResponseSingle",
            "status_code": 200,
        },
        {
            "path": "",
            "method": "put",
            "function": "update_current_user",
            "summary": "Update current user",
            "description": "Updates the current user's profile.",
            "response_model": "UserModel.ResponseSingle",
            "status_code": 200,
        },
        {
            "path": "",
            "method": "delete",
            "function": "delete_account",
            "summary": "Delete current user",
            "description": (
                "Marks the current user based on JWT token as deleted. AKA "
                "self-deletion. The answer says what retention keeps of the "
                "account's data and until when: eraser -> ISO time, or "
                '"forever" ({} when nothing is kept).'
            ),
            "status_code": 200,
        },
        {
            "path": "",
            "method": "patch",
            "function": "change_password",
            "summary": "Change user password",
            "description": "Changes the password for the current user account.",
            "response_model": "Dict[str, str]",
            "status_code": 200,
            "responses": {
                200: {
                    "description": "Password changed successfully",
                    "content": {
                        "application/json": {
                            "example": {"message": "Password changed successfully"}
                        }
                    },
                },
                401: {"description": "Current password is incorrect"},
            },
        },
        {
            "path": "/invitation",
            "method": "get",
            "function": "list_invitations_for_user",
            "summary": "Invitations awaiting the caller's answer",
            "description": "Pending, unexpired, unrevoked invitations addressed "
            "to the caller directly or by email, with team and role.",
            "response_model": "Dict[str, Any]",
            "status_code": 200,
        },
        {
            # An action on a code, not an update of a versioned row: POST,
            # so it is not held to If-Match.
            "path": "/invitation/answer",
            "method": "post",
            "function": "answer_invitation_by_code",
            # The method authenticates the presented token itself, to refuse
            # an API key: a code answers for a signed-in person.
            "auth_type": AuthType.NONE,
            "is_static": True,
            "summary": "Answer an invitation by its code",
            "description": """
            Posting {invitation_code, action: accept | decline} answers the
            invitation the code belongs to for the signed-in account: the
            code from an emailed link is enough. Accepting joins the team at
            the invitation's role; declining marks the account's own pending
            invitee row. An unknown, expired, used-up or revoked code is a
            404 with one body. A member of the team is answered 409. Guesses
            are limited per address and per account, as sign-ins are.
            """,
            "response_model": "Dict[str, Any]",
            "status_code": 200,
            "responses": {
                400: {"description": "Presented with an API key"},
                404: {"description": "No invitation answerable with this code"},
                409: {"description": "Already a member of the team"},
                429: {"description": "Too many attempts"},
            },
        },
    ]
    nested_resources: ClassVar[Dict[str, Any]] = {
        "user_team": {
            "child_resource_name": "user_team",
            "manager_property": "user_teams",
            "child_manager_class": lambda: getattr(
                __import__("zephyrex.logic.BLL_Auth", fromlist=["UserTeamManager"]),
                "UserTeamManager",
            ),
            # Read-only: a membership is granted, changed and removed through
            # the team (invitations, PATCH/DELETE /v1/team/{t}/user/{u}),
            # where TeamAuthority decides; a member never edits their own.
            "routes_to_register": ["get", "list"],
        },
        "metadata": {
            "child_resource_name": "metadata",
            "manager_property": "metadata",
            "child_manager_class": lambda: getattr(
                __import__(
                    "zephyrex.extensions.metadata.BLL_Metadata",
                    fromlist=["UserMetadataManager"],
                ),
                "UserMetadataManager",
            ),
            # child_network_model_cls will be inferred from the manager
        },
        "session": {
            "child_resource_name": "session",
            "manager_property": "sessions",
            # Session manager is provided by the ``auth_session`` extension,
            # imported when the route is built, not when this module loads.
            "child_manager_class": lambda: getattr(
                __import__(
                    "zephyrex.extensions.auth_session.BLL_Session",
                    fromlist=["SessionManager"],
                ),
                "SessionManager",
            ),
            "routes_to_register": ["list", "get"],
            "custom_routes": [
                {
                    "path": "",
                    "method": "delete",
                    "function": "revoke_all_user_sessions",
                    "summary": "Revoke all user sessions",
                    "description": "Revokes all sessions for a user.",
                    "status_code": 204,
                }
            ],
        },
    }

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] | None = None,
        target_team_id: Optional[str] | None = None,
        model_registry=None,
    ):
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
        )
        self._credentials = None
        self._metadata = None
        self._mfa_methods = None
        self._failed_logins = None
        self._user_teams = None
        self._sessions = None

    def _register_search_transformers(self):
        self.register_search_transformer("name", self._transform_name_search)

    def _transform_name_search(self, value):
        if not value:
            return []

        if isinstance(value, dict):
            return None

        escaped = (
            str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        search_value = f"%{escaped}%"
        db_model = self.DB
        return [
            or_(
                db_model.first_name.ilike(search_value, escape="\\"),
                db_model.last_name.ilike(search_value, escape="\\"),
                db_model.display_name.ilike(search_value, escape="\\"),
                db_model.username.ilike(search_value, escape="\\"),
            )
        ]

    @property
    def credentials(self):
        if self._credentials is None:
            self._credentials = UserCredentialManager(
                requester_id=self.requester.id,
                target_id=self.target_user_id,
                model_registry=self.model_registry,
            )
        return self._credentials

    @property
    def metadata(self):
        if self._metadata is None:
            factory = _metadata_hooks["user_manager_factory"]
            if factory is None:
                raise HTTPException(
                    status_code=503,
                    detail="metadata extension not loaded; user metadata unavailable",
                )
            self._metadata = factory(
                requester_id=self.requester.id,
                target_id=self.target_user_id,
                model_registry=self.model_registry,
            )
            # Factory returns None when MetadataModel isn't bound to *this*
            # registry (e.g. an extension fixture that loaded auth_mfa only).
            if self._metadata is None:
                raise HTTPException(
                    status_code=503,
                    detail="metadata extension not bound to this registry",
                )
        return self._metadata

    @property
    def failed_logins(self):
        """Return the failed-login manager from the ``auth_lockout``
        extension. Without it, the property is genuinely unavailable —
        core only knows that login failures should be tracked, not how
        to durably record them."""
        if self._failed_logins is None:
            factory = lockout_slots.manager_factory.provider
            if factory is None:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "auth_lockout extension not loaded; "
                        "failed-login records unavailable"
                    ),
                )
            self._failed_logins = factory(
                requester_id=self.requester.id,
                target_id=self.target_user_id,
                model_registry=self.model_registry,
            )
        return self._failed_logins

    @property
    def user_teams(self):
        if self._user_teams is None:
            from zephyrex.logic.BLL_Auth.user_team import UserTeamManager

            self._user_teams = UserTeamManager(
                requester_id=self.requester.id,
                target_id=self.target_user_id,
                model_registry=self.model_registry,
            )
        return self._user_teams

    @property
    def sessions(self):
        """Return the session manager from the ``auth_session`` extension.

        Without ``auth_session`` loaded, ``user.sessions`` is unavailable —
        a 503 surfaces so callers know to enable the extension. Core JWT
        issuance/verification still works (stateless) without the
        extension; only the per-user session surface requires it.
        """
        if self._sessions is None:
            factory = _session_hooks["manager_factory"]
            if factory is None:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "auth_session extension not loaded; "
                        "per-user session surface unavailable"
                    ),
                )
            self._sessions = factory(
                requester_id=self.requester.id,
                target_id=self.target_user_id,
                model_registry=self.model_registry,
            )
        return self._sessions

    def create(self, **kwargs):
        """Create a user directly: ROOT only (the admin CLI, ``record create
        user`` as ROOT), whatever ``REGISTRATION_MODE`` says; everyone else
        registers. Takes the registration fields, the account-state ones
        (``active``, ``mfa_count``) and an optional ``password``, checks
        them as ``register`` does and stores them through the same path."""
        from zephyrex.database.StaticPermissions import is_root_id

        if not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail="Users register; only root may create one directly",
            )
        self._strip_server_controlled_fields(kwargs)
        password = kwargs.pop("password", None)
        for key in ("email", "username"):
            if isinstance(kwargs.get(key), str):
                kwargs[key] = UserManager._normalize_identifier(kwargs[key]) or None
        unknown = sorted(set(kwargs) - REGISTRATION_FIELDS - ACCOUNT_STATE_FIELDS)
        if unknown:
            raise HTTPException(
                status_code=422, detail=f"Not settable on a user: {unknown}"
            )
        UserManager._validated_account(
            kwargs, password, self.model_registry, password_required=False
        )
        return UserManager._store_account(kwargs, password, self.model_registry)

    @staticmethod
    def _validated_account(
        fields: Dict[str, Any],
        password: Optional[str],
        model_registry: Any,
        *,
        password_required: bool,
    ) -> "UserModel.Create":
        """A new account's checks, shared by ``register`` and ``create``, in
        this order: the Create schema (422); a taken email (409; login
        matches email or username, ``_identifier_taken``); a missing email,
        or password where required (422); the password policy; a taken
        username (409)."""
        try:
            entity = UserModel.Create(
                **{k: v for k, v in fields.items() if k != "password"}
            )
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail={"message": "Validation error", "details": e.errors()},
            )
        if UserManager._identifier_taken(entity.email, model_registry):
            raise HTTPException(status_code=409, detail="Email already in use")
        if not fields.get("email") or (password_required and not password):
            raise HTTPException(
                status_code=422,
                detail=(
                    "Email and password are required."
                    if password_required
                    else "Email is required."
                ),
            )
        if password is not None:
            enforce_password_policy(password)
        if entity.username and UserManager._identifier_taken(
            entity.username, model_registry
        ):
            raise HTTPException(status_code=409, detail="Username already in use")
        return entity

    @staticmethod
    def _store_account(
        model_fields: Dict[str, Any], password: Optional[str], model_registry: Any
    ) -> "UserModel":
        """Store a checked account: the user row as ROOT, then, with a
        password, the user's own credential. The user owns and self-creates
        it so that the strict permission filter (which hides ROOT-created
        records from non-ROOT viewers) does not block them from listing or
        editing it during a password change."""
        user = UserModel.DB(model_registry.DB.manager.Base).create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            override_dto=model_registry.apply(UserModel),
            return_type="dto",
            **model_fields,
        )
        if password is not None:
            UserCredentialManager(
                requester_id=user.id,
                target_id=user.id,
                model_registry=model_registry,
            ).create(user_id=user.id, password=password)
        notify_auth_event("register", str(user.id), model_registry)
        return user  # type: ignore[no-any-return]

    def update(self, id: str, **kwargs):
        """Update a user with optional metadata"""
        from zephyrex.database.StaticPermissions import is_root_id

        # Account state is administrative: a user who could set their own
        # ``active`` or ``mfa_count`` could re-enable a disabled account or
        # switch off their MFA requirement.
        administrative = sorted(ACCOUNT_STATE_FIELDS & kwargs.keys())
        if administrative and not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail=f"Only root may set {', '.join(administrative)}",
            )
        # A verified email is recorded by a proof of the address
        # (logic/BLL_Auth/email_verified.py), never by an edit, root's either.
        if EMAIL_VERIFIED_FIELD in kwargs:
            raise HTTPException(
                status_code=403,
                detail=f"{EMAIL_VERIFIED_FIELD} is set by proving the address",
            )

        # The stored email and username are the normalized ones: login
        # matches them so. Neither may be another live user's email or
        # username, or login would match two users.
        email_changes = False
        if "email" in kwargs:
            if kwargs["email"]:
                kwargs["email"] = UserManager._normalize_identifier(kwargs["email"])
                if UserManager._identifier_taken(
                    kwargs["email"], self.model_registry, id
                ):
                    raise HTTPException(status_code=409, detail="Email already in use")
            email_changes = kwargs["email"] != _stored_email(id, self.model_registry)
        if isinstance(kwargs.get("username"), str):
            kwargs["username"] = (
                UserManager._normalize_identifier(kwargs["username"]) or None
            )
            try:
                refuse_email_like_username(kwargs["username"])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if kwargs["username"] and UserManager._identifier_taken(
                kwargs["username"], self.model_registry, id
            ):
                raise HTTPException(status_code=409, detail="Username already in use")

        # Extract metadata fields (non-model fields)
        metadata_fields = {}
        model_fields = {}

        # Get the model fields for comparison - use ModelRegistry if available to get extended model
        if self.model_registry and hasattr(self.model_registry, "get_extended_model"):
            extended_model = self.model_registry.get_extended_model(self.Model)
            if extended_model and hasattr(extended_model, "Update"):
                model_fields_set = set(extended_model.Update.__annotations__.keys())
            else:
                model_fields_set = set(self.Model.Update.__annotations__.keys())
        else:
            model_fields_set = set(self.Model.Update.__annotations__.keys())

        for key, value in kwargs.items():
            if key in model_fields_set:
                model_fields[key] = value
            else:
                metadata_fields[key] = value

        # Update the user
        user = super().update(id, **model_fields)
        # A proof was of the old address: the new one is unproved.
        if email_changes and user:
            from zephyrex.logic.BLL_Auth.email_verified import clear_email_verified

            clear_email_verified(id, self.model_registry)
            user = self.get(id=id)

        # Update metadata if provided
        if metadata_fields and user:
            existing_metadata = self.metadata.list(user_id=id)
            existing_metadata_dict = {item.key: item for item in existing_metadata}

            for key, value in metadata_fields.items():
                if key in existing_metadata_dict:
                    # Update existing metadata
                    self.metadata.update(
                        id=existing_metadata_dict[key].id,
                        value=str(value),
                    )
                else:
                    # Create new metadata
                    self.metadata.create(
                        user_id=id,
                        key=key,
                        value=str(value),
                    )

        return user

    @staticmethod
    def generate_jwt_token(
        user_id: str,
        email: str,
        timezone_str: str = "UTC",
        expiration_hours: int = JWT_LIFETIME_HOURS,
        session_key: Optional[str] | None = None,
        model_registry=None,
        authenticated_at: Optional[datetime] = None,
    ) -> str:
        """Generate a JWT token for authentication.

        ``auth_time`` is when the user last proved who they are:
        ``authenticated_at``, else now (a sign-in or a reauthentication).
        Step-up and OIDC ``max_age`` judge it, never ``iat``: a token minted
        without a proof (a paired device) must not look like one.

        Always carries ``jti`` (M-1) so token verification can enforce
        session revocation when the ``auth_session`` extension is loaded.

        When ``session_key`` is None and the ``auth_session`` extension is
        loaded, the registered ``issue_session`` hook persists a fresh
        ``SessionModel`` row tagged with the generated ``jti`` so the
        verify path can later check revocation/pending state. Without the
        extension the call falls back to a freshly-generated key but does
        not attempt persistence — JWT verification will still succeed on
        signature/exp/nbf/aud/iss/jti, but the token is not server-side
        revocable until ``auth_session`` is enabled.
        """
        now = datetime.now(timezone.utc)
        expiration = now + timedelta(hours=expiration_hours)
        # M-4 — emit ``nbf`` so the verify path can require it. Setting the
        # claim to ``now`` (with a small leeway on verify) prevents tokens
        # minted with a future ``nbf`` from sliding past the gate.
        not_before = now

        if session_key is None:
            issue_hook = _session_hooks["issue_session"]
            if issue_hook is not None:
                session_key = issue_hook(
                    user_id=user_id,
                    model_registry=model_registry,
                    expiration_hours=expiration_hours,
                    device_type="api",
                )
            else:
                session_key = secrets.token_hex(16)

        # M-1 — `aud` and `iss` so tokens minted by another deployment
        # sharing the same JWT_SECRET (dev↔staging accident) do not
        # cross-validate. Mandatory `jti` so revocation always engages.
        # M-4/M-5 — emit ``iat`` and ``nbf`` so the verify path can
        # require both; verify uses a small leeway to absorb skew.
        payload = {
            "sub": user_id,
            "email": email,
            "timezone": timezone_str,
            "exp": expiration,
            "iat": now,
            "auth_time": int(
                min(ensure_utc(authenticated_at), now).timestamp()
                if authenticated_at is not None
                else now.timestamp()
            ),
            "nbf": not_before,
            "aud": env("JWT_AUDIENCE"),
            "iss": env("JWT_ISSUER"),
            "jti": session_key,
        }
        return jwt.encode(payload, env("JWT_SECRET"), algorithm=env("JWT_ALGORITHM"))

    @staticmethod
    def _enforce_session_not_revoked(
        payload: Dict[str, Any], model_registry, db=None
    ) -> None:
        """Always require a ``jti`` claim (M-1). When the ``auth_session``
        extension is loaded, dispatch to its ``enforce_not_revoked`` hook
        which checks the bound row's ``is_active``, ``revoked``, and
        ``pending_state``. Without the extension, a present-and-non-empty
        ``jti`` is sufficient — the framework still requires it so that
        adding ``auth_session`` later is fully effective for tokens
        already in the wild.
        """
        session_key = payload.get("jti") if isinstance(payload, dict) else None
        if not session_key:
            raise HTTPException(
                status_code=401,
                detail="Token missing required `jti`; reauthenticate.",
            )
        enforce_hook = _session_hooks["enforce_not_revoked"]
        if enforce_hook is None:
            return

        from zephyrex.logic.RequestAuth import remember_session, session_verified
        from zephyrex.logic.SessionRevocation import session_revoked

        # Checked once per request: the JWT middleware and the route's auth
        # dependency both ask (RequestAuth; outside a request, always checked).
        if session_verified(session_key):
            return

        from zephyrex.logic.AbstractLogicManager import (
            _cache_sync_run,
            get_entity_cache,
        )

        cache = get_entity_cache()
        if cache is not None:
            try:
                cached = _cache_sync_run(
                    cache.get_by_field("session", "session_key", session_key)
                )
                # A cached "valid" counts only for a session not revoked since
                # (its cache delete may have failed): SessionRevocation.
                if cached is not None and not session_revoked(session_key):
                    remember_session(session_key)
                    return
            except Exception as error:  # the database answers instead
                logger.debug("Session cache read failed: %s", error)

        enforce_hook(payload, model_registry, db)
        remember_session(session_key)

        if cache is not None:
            try:
                _cache_sync_run(
                    cache.put(
                        "session",
                        session_key,
                        {"session_key": session_key, "valid": True},
                        {"session_key": session_key},
                    )
                )
            except Exception as error:  # the next request reads the database
                logger.debug("Session cache write failed: %s", error)

    @staticmethod
    def _decode_jwt(token: str) -> Dict[str, Any]:
        """Decode a JWT trying current secret, then previous for rotation."""

        def decode(secret: str) -> Dict[str, Any]:
            return jwt.decode(
                token,
                secret,
                algorithms=[env("JWT_ALGORITHM")],
                audience=env("JWT_AUDIENCE"),
                issuer=env("JWT_ISSUER"),
                leeway=JWT_LEEWAY_SECONDS,
                options={"require": ["exp", "nbf", "iat", "jti", "aud", "iss"]},
            )

        try:
            return decode(env("JWT_SECRET"))
        except jwt.InvalidSignatureError:
            previous = env("JWT_SECRET_PREVIOUS")
            if previous:
                return decode(previous)
            raise

    @staticmethod
    def verify_token(
        token: str,
        model_registry=None,
    ) -> Dict[str, Any]:
        """Verify a JWT token and return user information"""
        if model_registry is None:
            raise ValueError("model_registry is required for verify_token")

        try:
            payload = UserManager._decode_jwt(token)

            UserManager._enforce_session_not_revoked(payload, model_registry)

            from zephyrex.logic.AbstractLogicManager import (
                REQUESTER_CACHE_TABLE,
                _cache_sync_run,
                get_entity_cache,
            )

            cache = get_entity_cache()
            if cache is not None:
                try:
                    cached_user = _cache_sync_run(
                        cache.get_by_id(REQUESTER_CACHE_TABLE, payload["sub"])
                    )
                    if cached_user is not None:
                        # A deleted account's token is void, cached or not.
                        if isinstance(cached_user, dict) and cached_user.get(
                            "deleted_at"
                        ):
                            raise HTTPException(status_code=401, detail="Invalid token")
                        user = UserModel.model_validate(cached_user)
                        if not user.active:
                            raise HTTPException(status_code=401, detail="Inactive user")
                        return {"id": user.id, "email": user.email}
                except HTTPException:
                    raise
                except Exception as error:  # the database answers instead
                    logger.debug("Token user cache read failed: %s", error)

            # A deleted user's token is void. (A soft delete through the
            # manager evicts the cache.)
            from zephyrex.logic.RootAccess import live_rows

            live = live_rows(
                UserModel, model_registry, where=lambda db: [db.id == payload["sub"]]
            )
            if len(live) != 1:
                raise HTTPException(status_code=401, detail="Invalid token")
            user = live[0]
            if not user.active:
                raise HTTPException(status_code=401, detail="Inactive user")

            if cache is not None:
                try:
                    dto_dict = (
                        user.model_dump(mode="json")
                        if hasattr(user, "model_dump")
                        else {"id": user.id, "email": user.email, "active": user.active}
                    )
                    _cache_sync_run(
                        cache.put(
                            REQUESTER_CACHE_TABLE,
                            payload["sub"],
                            dto_dict,
                            (
                                {"email": user.email}
                                if hasattr(user, "email") and user.email
                                else None
                            ),
                        )
                    )
                except Exception as error:  # the next request reads the database
                    logger.debug("Token user cache write failed: %s", error)

            return {"id": user.id, "email": user.email}
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token has expired")
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="Invalid token")
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Token verification failed: %s", e, exc_info=True)
            raise HTTPException(status_code=401, detail="Token verification failed")

    @staticmethod
    def _decode_basic_auth(authorization: str) -> tuple[str, str]:
        """Decode a Basic ``Authorization`` header into ``(identifier, password)``.

        Strips the ``Basic `` scheme prefix, base64-decodes the credential
        payload, and splits it on the first ``:``. Raises a 401 with a single
        converged detail on any malformed input — bad base64, non-UTF-8 bytes,
        or a missing ``:`` separator. Decode only: it neither looks up the user
        nor verifies the password.
        """
        import base64

        encoded = authorization.replace("Basic ", "").strip()
        try:
            decoded = base64.b64decode(encoded).decode("utf-8")
        except ValueError as exc:
            raise HTTPException(
                status_code=401, detail="Invalid Basic authentication header"
            ) from exc
        if ":" not in decoded:
            raise HTTPException(
                status_code=401, detail="Invalid Basic authentication header"
            )
        identifier, password = decoded.split(":", 1)
        return identifier, password

    @staticmethod
    def _normalize_identifier(identifier: str) -> str:
        """Normalize an email/username identifier for consistent matching.

        Applies NFKC Unicode normalization, lowercases, and strips surrounding
        whitespace. Used at both registration and login so a given user
        normalizes to the exact same stored/looked-up value on both paths.
        """
        import unicodedata

        return unicodedata.normalize("NFKC", identifier).lower().strip()

    @staticmethod
    def _signs_in_as(UserDB: Any, identifier: str) -> Any:
        """The filter for users whom the normalized ``identifier`` signs in
        as: their email or their username. Emails and usernames are one
        namespace because login matches either. A username compares
        lowercased, so one stored as entered, before usernames were
        normalized on write, still matches."""
        return or_(
            UserDB.email == identifier,
            func.lower(UserDB.username) == identifier,
        )

    @staticmethod
    def _identifier_taken(
        identifier: str, model_registry: Any, exclude_user_id: Optional[str] = None
    ) -> bool:
        """Whether a live user other than ``exclude_user_id`` signs in by the
        normalized ``identifier``. Register and update refuse such an email or
        username: a second holder would make login match two users and so
        lock out the first. A deleted user's identifiers are free."""
        UserDB = UserModel.DB(model_registry.DB.manager.Base)
        filters = [
            UserManager._signs_in_as(UserDB, identifier),
            UserDB.deleted_at.is_(None),
        ]
        if exclude_user_id is not None:
            filters.append(UserDB.id != exclude_user_id)
        return bool(
            UserDB.exists(
                requester_id=env("ROOT_ID"),
                model_registry=model_registry,
                filters=filters,
            )
        )

    @staticmethod
    def provision_external(
        model_registry: Any,
        *,
        method: str,
        email: Optional[str],
        **profile: Any,
    ) -> "UserModel":
        """A new account for an identity a sign-in consumer vouches for, as
        ``REGISTRATION_MODE`` allows: the one rule of
        logic/BLL_Auth/admission.py (#90). ``closed`` and an ``invite``
        without an invitation pending for ``email`` refuse with its 403
        naming ``method``; the invitations admitted on are applied to the
        account.

        ``email`` must be one the consumer vouches for (a verified
        assertion, an operator-trusted certificate or proxy), or None; it
        is the address invitations are matched and applied by. ``profile``
        holds the other user fields (``display_name``, names). The account
        is stored by ``store_external``."""
        from zephyrex.logic.BLL_Auth.admission import (
            admit_new_account,
            apply_admission,
        )

        invitations = admit_new_account(method, email, model_registry)
        user = UserManager.store_external(model_registry, email=email, **profile)
        apply_admission(invitations, str(user.id), model_registry, vouched_email=email)
        return user

    @staticmethod
    def store_external(
        model_registry: Any, *, email: Optional[str], **profile: Any
    ) -> "UserModel":
        """Store a passwordless account a sign-in consumer made, after its
        own registration rules: the user row as ROOT, through
        ``_store_account`` as ``register`` and ``create`` do.

        The email is normalized as registration stores it. One another live
        user signs in by (their email or username: login matches either,
        ``_identifier_taken``) is refused with 409, as ``register`` refuses
        it: a second holder would make login match two users and lock the
        first out. The consumers link an identity to the account that has
        its email before they get here, so what this refuses is an address
        that is someone's username."""
        fields: Dict[str, Any] = {k: v for k, v in profile.items() if v is not None}
        if email:
            email = UserManager._normalize_identifier(email)
            if UserManager._identifier_taken(email, model_registry):
                raise HTTPException(status_code=409, detail="Email already in use")
        fields["email"] = email or None
        return UserManager._store_account(fields, None, model_registry)

    @staticmethod
    def user_id_for_verified_email(
        email: Optional[str], model_registry: Any
    ) -> Optional[str]:
        """The one live account an external identity's vouched-for email
        names, for linking that identity on its first sign-in. The email is
        matched as registration stores it (``_normalize_identifier``).

        None without an email or without such an account; 403 when it is an
        internal account's (``refuse_internal_account``). The filter is
        uq_users_email_live's own predicate, so it matches at most one row.
        """
        if not email:
            return None
        UserDB = UserModel.DB(model_registry.DB.manager.Base)
        users: List[Dict[str, Any]] = UserDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                UserDB.email == UserManager._normalize_identifier(email),
                UserDB.deleted_at.is_(None),
            ],
        )
        if not users:
            return None
        refuse_internal_account(users[0]["id"])
        return str(users[0]["id"])

    @staticmethod
    def _resolve_issued_api_key(
        model_registry: Any, candidates: tuple[Optional[str], ...]
    ) -> Optional[str]:
        """Resolve the first issued API key among ``candidates`` to its user id.

        Dispatches through ``resolve_api_key_principal_slot`` (registered
        by the auth_api_keys extension); returns ``None`` when the extension is
        not loaded or no candidate is a live user-bound key. JWT-shaped values
        are skipped: an issued key is opaque (no ``.`` separators), so a JWT
        can never match and hashing it would cost a lookup on every request.
        """
        resolve_principal = resolve_api_key_principal_slot.provider
        if resolve_principal is None:
            return None
        seen: set[str] = set()
        for candidate in candidates:
            if (
                not candidate
                or candidate in seen
                or candidate.count(".") >= _JWT_SEPARATOR_COUNT
            ):
                continue
            seen.add(candidate)
            user_id = resolve_principal(candidate, model_registry)
            if user_id is not None:
                return user_id
        return None

    @staticmethod
    def auth(
        model_registry,
        authorization: Optional[str] = Header(None),
        request: Request | RequestInfo | Dict[str, Any] | None = None,
    ) -> UserModel:
        """Authenticate a user from Authorization header"""
        if isinstance(request, dict):
            request = RequestInfo(request)
        # bypass auth for user registration
        if (
            request
            and str(request.url).endswith("/v1/user")
            and request.method == "POST"
        ):
            return None  # type: ignore[return-value]

        if not authorization:
            raise HTTPException(
                status_code=401, detail="Authorization header is missing!"
            )

        db_manager = model_registry.DB
        if db_manager is None:
            raise ValueError("db_manager is required for auth")

        db = db_manager.get_session()

        try:
            from zephyrex.database.StaticPermissions import is_root_id
            from zephyrex.logic.RequestAuth import (
                ROOT_KEY,
                SERVER_KEY,
                remember_authentication,
                token_authenticated_at,
            )

            if authorization.startswith("Bearer"):
                # JWT Token authentication
                token = (
                    authorization.replace("Bearer ", "").replace("bearer ", "").strip()
                )

                # H-6 — API-key path uses the canonical resolver. X-API-Key
                # takes precedence; if the Bearer token itself is one of the
                # configured keys (legacy clients) honour that too. The
                # mapping is consistent with the REST factory and GraphQL
                # context — three transports, one decision.
                from zephyrex.lib.InboundSecurity import (
                    resolve_principal_from_api_key,
                )

                api_key_header = request.headers.get("X-API-Key") if request else None
                principal = resolve_principal_from_api_key(api_key_header)
                if not principal and token:
                    principal = resolve_principal_from_api_key(token)
                if principal:
                    remember_authentication(
                        ROOT_KEY if is_root_id(principal) else SERVER_KEY, None
                    )
                    return (  # type: ignore[no-any-return]
                        db.query(UserModel.DB(db_manager.Base))
                        .filter(UserModel.DB(db_manager.Base).id == principal)
                        .first()
                    )

                # Keys issued by the auth_api_keys extension, consulted only
                # after the env-configured keys. A matching issued key binds
                # the request to the key's owning user; an unknown, revoked,
                # expired, or team-only key falls through to the JWT path,
                # which rejects it as an invalid token.
                issued_key_user_id = UserManager._resolve_issued_api_key(
                    model_registry, (api_key_header, token)
                )
                if issued_key_user_id is not None:
                    KeyUserDB = UserModel.DB(db_manager.Base)
                    key_user: Optional[UserModel] = (
                        db.query(KeyUserDB)
                        .filter(
                            KeyUserDB.id == issued_key_user_id,
                            KeyUserDB.deleted_at.is_(None),
                        )
                        .first()
                    )
                    if key_user is None:
                        raise HTTPException(status_code=401, detail="Invalid API key")
                    if not key_user.active:
                        raise HTTPException(
                            status_code=403, detail="User account is disabled"
                        )
                    remember_authentication("api_key", None)
                    return key_user

                try:
                    payload = UserManager._decode_jwt(token)
                    remember_authentication("session", token_authenticated_at(payload))

                    # If the token carries a `jti`, the bound session must
                    # still be active. A revoked session invalidates every
                    # bearer token issued for it.
                    UserManager._enforce_session_not_revoked(
                        payload, model_registry, db=db
                    )

                    UserDB = UserModel.DB(db_manager.Base)
                    # A deleted account's still-unexpired tokens are void:
                    # the token is as invalid as one for no user at all.
                    user = (
                        db.query(UserDB)
                        .filter(
                            UserDB.id == payload["sub"], UserDB.deleted_at.is_(None)
                        )
                        .first()
                    )
                    if user and user.active:
                        _remember_for_managers(UserDB, user)
                    if not user:
                        raise HTTPException(status_code=401, detail="Invalid token")

                    if not user.active:
                        raise HTTPException(
                            status_code=403, detail="User account is disabled"
                        )

                    return user  # type: ignore[no-any-return]
                except jwt.ExpiredSignatureError:
                    raise HTTPException(status_code=401, detail="Token has expired")
                except jwt.InvalidTokenError:
                    raise HTTPException(status_code=401, detail="Invalid token")

            else:
                # Per-request authentication accepts Bearer/JWT (and API keys)
                # only. Basic credentials are exchanged for a token at the login
                # endpoint (POST /v1/user/authorize -> UserManager.login); they
                # are not a valid per-request scheme on protected routes, so any
                # non-Bearer header is rejected here rather than re-implementing
                # a second password-verification path.
                raise HTTPException(
                    status_code=401,
                    detail="Unsupported authorization method; use a Bearer token",
                )
        finally:
            db.close()

    def verify_password(self, user_id: str, password: str) -> bool:
        """Verify a user's password"""
        credentials = UserCredentialModel.DB(self.model_registry.DB.manager.Base).list(
            requester_id=self.requester_id,
            model_registry=self.model_registry,
            user_id=user_id,
            filters=[
                UserCredentialModel.DB(
                    self.model_registry.DB.manager.Base
                ).password_changed_at
                == None
            ],
        )

        if not credentials or not credentials[0]["password_hash"]:
            return False

        return password_matches(password, credentials[0]["password_hash"])

    def get_metadata(self) -> Dict[str, str]:
        """Get all metadata for the target user (via metadata extension)."""
        list_hook = _metadata_hooks["list_user_metadata"]
        if list_hook is None:
            return {}
        metadata_items = list_hook(self.target_user_id, self.model_registry)
        return {item.key: item.value for item in metadata_items}

    def revoke_all_user_sessions(self, user_id: str):
        """Revoke all sessions for a user (nested custom route method)"""
        return self.sessions.revoke_all_user_sessions(user_id=user_id)

    # H-8 — IP-keyed brute-force lockout. Per-user counting (the existing
    # FailedLoginAttempt-driven gate) is necessary but insufficient: an
    # attacker rotating across hundreds of usernames never trips it. This
    # tracker is process-local; multi-worker deployments wire a shared
    # backend via `LockoutTracker.set_backend(...)` (same swap as the
    # rate-limit counter).
    _lockout_tracker: ClassVar[LockoutTracker] = LockoutTracker(
        LockoutPolicy(failures_per_window=10, window_seconds=900, lockout_seconds=1800)
    )

    # Login-specific models (not part of the main entity model system)
    class UserLoginModel(BaseModel):
        email: str = Field(..., description="User's email or username")
        password: str = Field(..., description="User's password")

    @staticmethod
    def _complete_login(
        user: Dict[str, Any], model_registry: Any, response: Response
    ) -> Dict[str, Any]:
        """Issue the session and build the login response for a user whose
        credentials (and second factor, when they have one) are proven: the
        token in the body for API clients, and in the session cookies for
        browsers. Shared by password login, the MFA challenge step and every
        sign-in extension; an internal account is refused here (403), and so
        is anyone a loaded extension's login check refuses
        (``register_login_check``), before any session exists."""
        refuse_internal_account(user["id"])
        run_login_checks(str(user["id"]), model_registry)

        # Login successful — issue the session row first (when
        # ``auth_session`` is loaded) so its key becomes the JWT's
        # ``jti``. Revoking the session row then invalidates every
        # bearer token bound to it (see ``_enforce_session_not_revoked``).
        user_timezone = (
            user.get("timezone", "UTC")
            if isinstance(user, dict)
            else getattr(user, "timezone", "UTC")
        )
        issue_hook = _session_hooks["issue_session"]
        if issue_hook is not None:
            session_key = issue_hook(
                user_id=user["id"],
                model_registry=model_registry,
                # Login defaults to a 30-day session; 24h JWT exp is
                # carried by ``generate_jwt_token`` independently.
                expiration_hours=24 * 30,
                device_type="web",
            )
        else:
            session_key = secrets.token_hex(16)
        token = UserManager.generate_jwt_token(
            user_id=str(user["id"]),
            email=user["email"],
            timezone_str=user_timezone,
            session_key=session_key,
        )
        notify_auth_event("login", str(user["id"]), model_registry)
        return UserManager._login_response(
            user, model_registry, response, token, session_key
        )

    @staticmethod
    def _login_response(
        user: Dict[str, Any],
        model_registry: Any,
        response: Response,
        token: str,
        session_key: str,
    ) -> Dict[str, Any]:
        """The login response for ``token`` (the session ``session_key``'s):
        the user, their preferences and teams, and the session cookies."""
        root_id = env("ROOT_ID")

        # Get user preferences via metadata extension hook (Scope #3).
        preferences: Dict[str, str] = {}
        list_prefs = _metadata_hooks["list_preferences"]
        if list_prefs is not None:
            try:
                preferences = list_prefs(user["id"], model_registry) or {}
            except Exception as error:  # an extension's bug: no preferences
                logger.warning(
                    "list_preferences hook failed for user %s: %s", user["id"], error
                )

        # Get user teams with roles
        from zephyrex.logic.BLL_Auth.user_team import UserTeamModel
        from zephyrex.logic.BLL_Auth.team import TeamModel
        from zephyrex.logic.BLL_Auth.role import RoleModel

        user_teams = UserTeamModel.DB(model_registry.DB.manager.Base).list(
            requester_id=root_id,
            model_registry=model_registry,
            user_id=user["id"],
            enabled=True,
        )

        # E1 (#230) — batch-load the referenced teams and roles with a
        # single ``id.in_(...)`` query each and build id->row maps, rather
        # than firing TeamModel.get + RoleModel.get per membership (the old
        # 2N-query pattern on every successful login). Mirrors the batched
        # lookup already used by ``UserTeamManager.search``. Uses
        # ``requester_id=root_id`` for both queries, exactly as the
        # per-item gets did, so soft-delete/permission handling is
        # identical.
        TeamDB = TeamModel.DB(model_registry.DB.manager.Base)
        RoleDB = RoleModel.DB(model_registry.DB.manager.Base)
        team_ids = {ut["team_id"] for ut in user_teams if ut["team_id"]}
        role_ids = {ut["role_id"] for ut in user_teams if ut["role_id"]}

        team_map: Dict[str, Any] = {}
        role_map: Dict[str, Any] = {}
        if team_ids:
            team_map = {
                team["id"]: team
                for team in TeamDB.list(
                    requester_id=root_id,
                    model_registry=model_registry,
                    filters=[TeamDB.id.in_(team_ids)],
                )
            }
        if role_ids:
            role_map = {
                role["id"]: role
                for role in RoleDB.list(
                    requester_id=root_id,
                    model_registry=model_registry,
                    filters=[RoleDB.id.in_(role_ids)],
                )
            }

        teams_with_roles = []
        for user_team in user_teams:
            # A live membership of a soft-deleted team, or with a deleted
            # role, grants nothing: leave it out (ROOT's reads are live, so
            # the deleted row is not in the map).
            team = team_map.get(user_team["team_id"])
            role = role_map.get(user_team["role_id"])
            if team is None or role is None:
                continue

            # Ensure the key is serializable
            if isinstance(user_team["expires_at"], datetime):
                user_team["expires_at"] = user_team["expires_at"].isoformat()
            if isinstance(user_team["created_at"], datetime):
                user_team["created_at"] = user_team["created_at"].isoformat()
            if isinstance(user_team["updated_at"], datetime):
                user_team["updated_at"] = user_team["updated_at"].isoformat()

            teams_with_roles.append(
                {
                    "team_id": user_team["team_id"],
                    "user_team_id": user_team["id"],
                    "team_name": team["name"],
                    "role_id": user_team["role_id"],
                    "role_name": role["name"],
                    "user_team": user_team,
                    "role": role,
                    "team": team,
                }
            )

        result = {
            "user": user,
            "token": token,
            "preferences": preferences,
            "teams": teams_with_roles,
            "session_key": session_key,
        }

        issue_browser_session(response, token)
        return result

    @staticmethod
    def logout(
        authorization: Optional[str], model_registry: Any, response: Response
    ) -> None:
        """Revoke the session the presented JWT belongs to (from the header
        or, for a browser, the session cookie) and clear the session cookies.

        The token is authenticated first, so a missing, invalid, expired or
        already-revoked token is a 401. Without the auth_session extension
        tokens are stateless and expire on their own; there is nothing
        server-side to revoke."""
        UserManager.auth(model_registry=model_registry, authorization=authorization)
        token = (authorization or "").removeprefix("Bearer ").strip()
        try:
            session_key = UserManager._decode_jwt(token)["jti"]
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=400, detail="Logout ends a JWT session, not an API key"
            )
        revoke = _session_hooks["revoke_session_key"]
        if revoke is not None:
            revoke(session_key=session_key, model_registry=model_registry)
            from zephyrex.logic.RequestAuth import forget_session

            forget_session(session_key)
        clear_session_cookies(response)

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def login(
        login_data: Dict[str, Any] | None = None,
        ip_address: str | None = None,
        req_uri: Optional[str] | None = None,
        authorization: Optional[str] | None = None,
        model_registry=None,
        *,
        response: Response,
    ) -> Dict[str, Any]:
        """Process user login from various input methods.

        Decorated with ``@rate_limit("10/min", scope="ip")`` (Item 71b) so
        login is throttled per source IP. The decorator stamps metadata
        consumed by the FastAPI middleware that turns burst floods into
        429 responses.

        Brute-force lockout (Item 71c) is enforced inline below via
        ``UserManager._lockout_tracker``: 5 failures within a 15-minute
        sliding window lock the actor for 30 minutes. Lockout state is
        persisted in the ``auth_lockout`` table so it survives restarts.
        """
        if model_registry is None:
            raise ValueError("model_registry is required for login")

        # Extract credentials from Basic Auth header if provided
        if authorization and authorization.startswith("Basic "):
            identifier, password = UserManager._decode_basic_auth(authorization)
            login_data = {"email": identifier, "password": password}

        if not login_data:
            raise HTTPException(status_code=400, detail="Invalid Authorization header.")

        # H-8 — IP-keyed lockout check before any DB work. An attacker
        # rotating usernames against a single IP trips this even if no
        # individual user account is locked.
        lockout_key = ip_address or "unknown"
        if UserManager._lockout_tracker.is_locked(lockout_key, "password_login"):
            remaining = UserManager._lockout_tracker.remaining_lockout_seconds(
                lockout_key, "password_login"
            )
            raise HTTPException(
                status_code=429,
                detail="Too many failed attempts. Try again later.",
                headers={"Retry-After": str(int(remaining or 60))},
            )

        login_model = UserManager.UserLoginModel(**login_data)
        normalized_identifier = UserManager._normalize_identifier(login_model.email)

        # The one live user signing in by this email or username.
        UserDB = UserModel.DB(model_registry.DB.manager.Base)
        user = UserDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                UserManager._signs_in_as(UserDB, normalized_identifier),
                UserDB.deleted_at.is_(None),
            ],
        )
        if len(user) != 1:
            if user:
                logger.warning("Login identifier names %s live users", len(user))
            UserManager._lockout_tracker.record_failure(lockout_key, "password_login")
            # Burn the same bcrypt time as a real password check to
            # prevent timing-based username enumeration.
            password_matches(login_model.password or "x", _DUMMY_BCRYPT_HASH)
            notify_auth_event("login_failed", None, model_registry, ip_address)
            raise HTTPException(status_code=401, detail="Invalid credentials")

        user = user[0]

        # Per-user threshold gate (auth_lockout extension when loaded).
        # The IP-keyed in-memory lockout above is the always-on defense.
        lockout_slots.assert_within_threshold.call_or(None, user["id"], model_registry)

        # Check if user account is active
        if not user["active"]:
            lockout_slots.record_failure.call_or(
                None, user["id"], ip_address, model_registry
            )
            notify_auth_event(
                "login_failed", str(user["id"]), model_registry, ip_address
            )
            raise HTTPException(status_code=401, detail="Invalid credentials")

        # Handle password-based login
        if login_model.password:
            credential = UserCredentialModel.DB(model_registry.DB.manager.Base).get(
                requester_id=user["id"],
                model_registry=model_registry,
                user_id=user["id"],
                filters=[
                    UserCredentialModel.DB(
                        model_registry.DB.manager.Base
                    ).password_changed_at
                    == None,
                    UserCredentialModel.DB(model_registry.DB.manager.Base).deleted_at
                    == None,
                ],
                allow_nonexistent=True,
            )
            # A user with no password (one created by single sign-on) is
            # checked against the dummy hash, so the refusal takes as long.
            current_hash = credential["password_hash"] if credential else None
            password_ok = (
                password_matches(
                    login_model.password, current_hash or _DUMMY_BCRYPT_HASH
                )
                and current_hash is not None
            )

            if not password_ok:
                # Check if there is an older password that matches
                Credential = UserCredentialModel.DB(model_registry.DB.manager.Base)
                with model_registry.DB.manager._get_db_session(
                    auto_commit=False
                ) as session:
                    old_credentials = (
                        session.query(Credential)
                        .filter(
                            Credential.user_id == user["id"],
                            Credential.password_changed_at != None,
                        )
                        .order_by(Credential.password_changed_at.desc())
                        .first()
                    )

                if old_credentials and password_matches(
                    login_model.password, old_credentials.password_hash
                ):
                    logger.info(
                        "Login attempt used a previously valid password "
                        "(changed %s)",
                        old_credentials.password_changed_at.strftime("%Y-%m"),
                    )
                    notify_auth_event(
                        "login_failed", str(user["id"]), model_registry, ip_address
                    )
                    raise HTTPException(
                        status_code=401,
                        detail="Invalid credentials",
                    )
                else:
                    lockout_slots.record_failure.call_or(
                        None, user["id"], ip_address, model_registry
                    )
                    # H-8 — record IP-keyed failure too.
                    UserManager._lockout_tracker.record_failure(
                        lockout_key, "password_login"
                    )
                    notify_auth_event(
                        "login_failed", str(user["id"]), model_registry, ip_address
                    )
                    raise HTTPException(status_code=401, detail="Invalid credentials")

        else:
            # Credentials come in the Authorization header: an auth answer,
            # so 400 like the header's other refusals, not a field's 422.
            raise HTTPException(
                status_code=400, detail="Either password or token is required"
            )

        # H-8 — successful auth clears the IP-keyed counter so a user
        # who misremembered their password once does not carry the
        # failure into the next legitimate attempt.
        UserManager._lockout_tracker.clear(lockout_key, "password_login")

        challenge = UserManager.mfa_challenge(str(user["id"]), model_registry)
        if challenge is not None:
            return challenge
        return UserManager._complete_login(user, model_registry, response)

    @staticmethod
    def mfa_challenge(
        user_id: str, model_registry: Any, session_key: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """For a user with a verified second factor, the challenge any first
        factor (password, magic link) yields instead of a session:
        ``{mfa_required, challenge_token, methods}``, redeemed at POST
        /v1/user/authorize/mfa (or at the route of the extension whose
        method the user picks, such as /v1/webauthn/mfa). ``methods`` is
        every registered source's (see ``register_mfa_source``). None for a
        user without one."""
        methods = mfa_login_methods(user_id, model_registry)
        if not methods:
            return None
        return {
            "mfa_required": True,
            "challenge_token": issue_single_use_token(
                audience=MFA_CHALLENGE_AUDIENCE,
                subject=user_id,
                ttl_seconds=MFA_CHALLENGE_TTL_SECONDS,
                # Reauthenticating: the challenge renews this session of
                # ``user_id``'s and never makes one (complete_mfa_challenge).
                claims=(
                    {REAUTHENTICATED_SESSION_CLAIM: session_key}
                    if session_key is not None
                    else None
                ),
            ),
            "methods": methods,
        }

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def login_mfa(
        body: Dict[str, Any], model_registry: Any, response: Response
    ) -> Dict[str, Any]:
        """Second step of an MFA login: exchange the challenge issued by
        POST /authorize and a current TOTP or recovery code for the normal
        login response. A wrong code leaves the challenge usable until it
        expires (attempts are bounded by the MFA verification lockout); a
        right one spends it. The code may be any code-based source's."""
        try:
            claims = read_single_use_token(
                str(body.get("challenge_token") or ""),
                audience=MFA_CHALLENGE_AUDIENCE,
            )
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=401, detail="Invalid or expired MFA challenge"
            )
        user_id = str(claims["sub"])
        code = str(body.get("code") or "")
        if not code or not verify_mfa_login_code(user_id, code, model_registry):
            notify_auth_event("login_failed", user_id, model_registry)
            raise HTTPException(status_code=401, detail="Invalid MFA code")
        if not redeem_single_use_token(claims):
            raise HTTPException(status_code=401, detail="MFA challenge already used")
        users = UserModel.DB(model_registry.DB.manager.Base).list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=user_id,
        )
        # The account may have been disabled since the password step.
        if len(users) != 1 or not users[0]["active"] or users[0]["deleted_at"]:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return UserManager.complete_mfa_challenge(
            claims, users[0], model_registry, response
        )

    @staticmethod
    def complete_mfa_challenge(
        claims: Dict[str, Any],
        user: Dict[str, Any],
        model_registry: Any,
        response: Response,
    ) -> Dict[str, Any]:
        """Finish an answered MFA challenge for ``user`` (its ``sub``): a
        login challenge makes a new session; a reauthentication challenge
        renews the one session it names, of this same user, and makes none.
        Every MFA source's verify route ends here."""
        session_key = claims.get(REAUTHENTICATED_SESSION_CLAIM)
        if session_key:
            return UserManager.renew_session(
                user, str(session_key), model_registry, response
            )
        return UserManager._complete_login(user, model_registry, response)

    @staticmethod
    def renew_session(
        user: Dict[str, Any],
        session_key: str,
        model_registry: Any,
        response: Response,
    ) -> Dict[str, Any]:
        """``user`` proved a credential again inside their session
        ``session_key``: a token for the same session with a fresh ``iat``,
        and the login response with it. With auth_session loaded the row's
        ``jwt_issued_at`` is renewed in one conditional statement, so a
        session revoked meanwhile (or another user's) is refused, 401, and
        never revived."""
        refuse_internal_account(user["id"])
        run_login_checks(str(user["id"]), model_registry)
        renew = _session_hooks["renew_session"]
        if renew is not None and not renew(
            session_key=session_key,
            user_id=str(user["id"]),
            model_registry=model_registry,
        ):
            raise HTTPException(status_code=401, detail="Session has been revoked")
        from zephyrex.logic.RequestAuth import forget_session

        forget_session(session_key)
        token = UserManager.generate_jwt_token(
            user_id=str(user["id"]),
            email=user["email"],
            timezone_str=(
                user.get("timezone") or "UTC"
                if isinstance(user, dict)
                else getattr(user, "timezone", None) or "UTC"
            ),
            session_key=session_key,
        )
        return UserManager._login_response(
            user, model_registry, response, token, session_key
        )

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def reauthenticate(
        body: Dict[str, Any] | None = None,
        ip_address: str | None = None,
        authorization: Optional[str] = None,
        model_registry: Any = None,
        *,
        response: Response,
    ) -> Dict[str, Any]:
        """Prove the password again inside the current session (step-up).

        The presented token is authenticated as logout does and must be a
        session JWT. The password is checked against the requester's own
        credential only: there is no identifier to name another account.
        It is throttled and counted like a login; a wrong one is a 401 that
        leaves the session alone (``insufficient_user_authentication``). When
        the per-user lockout refuses, the session is revoked as well: wrong
        passwords from inside a live session are a stolen session's mark.
        Proven, a user with a second factor gets a challenge bound to this
        session; one without gets ``renew_session``."""
        if model_registry is None:
            raise ValueError("model_registry is required for reauthenticate")
        requester = UserManager.auth(
            model_registry=model_registry, authorization=authorization
        )
        token = (authorization or "").removeprefix("Bearer ").strip()
        try:
            session_key = str(UserManager._decode_jwt(token)["jti"])
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=400,
                detail="Reauthentication renews a session, not an API key",
            )
        user_id = str(requester.id)
        users = UserModel.DB(model_registry.DB.manager.Base).list(
            requester_id=env("ROOT_ID"), model_registry=model_registry, id=user_id
        )
        if len(users) != 1 or not users[0]["active"]:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        user = users[0]

        lockout_key = ip_address or "unknown"
        if UserManager._lockout_tracker.is_locked(lockout_key, "password_login"):
            remaining = UserManager._lockout_tracker.remaining_lockout_seconds(
                lockout_key, "password_login"
            )
            raise HTTPException(
                status_code=429,
                detail="Too many failed attempts. Try again later.",
                headers={"Retry-After": str(int(remaining or 60))},
            )
        UserManager._within_reauthentication_threshold(
            user_id, session_key, model_registry
        )

        password = str((body or {}).get("password") or "")
        if not UserManager._password_is_current(user_id, password, model_registry):
            UserManager._lockout_tracker.record_failure(lockout_key, "password_login")
            lockout_slots.record_failure.call_or(
                None, user_id, ip_address, model_registry
            )
            notify_auth_event("login_failed", user_id, model_registry, ip_address)
            UserManager._within_reauthentication_threshold(
                user_id, session_key, model_registry
            )
            raise reauthentication_refusal()
        UserManager._lockout_tracker.clear(lockout_key, "password_login")

        challenge = UserManager.mfa_challenge(user_id, model_registry, session_key)
        if challenge is not None:
            return challenge
        return UserManager.renew_session(user, session_key, model_registry, response)

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def answer_invitation_by_code(
        body: Dict[str, Any] | None = None,
        ip_address: str | None = None,
        authorization: Optional[str] = None,
        model_registry: Any = None,
    ) -> Dict[str, Any]:
        """Answer the invitation ``invitation_code`` belongs to for the
        presented session's account (the auth_invitations
        ``answer_by_code`` hook). A code admits whoever holds it, so it is
        answered for a signed-in person only, never an API key (400), and
        attempts are counted per account as well as per address (the
        route's limit): 429 past them."""
        if model_registry is None:
            raise ValueError("model_registry is required to answer an invitation")
        requester = UserManager.auth(
            model_registry=model_registry, authorization=authorization
        )
        token = (authorization or "").removeprefix("Bearer ").strip()
        try:
            UserManager._decode_jwt(token)
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=400,
                detail="An invitation is answered by a signed-in person, not an API key",
            )
        user_id = str(requester.id)
        count, window = parse_rate_spec(DEFAULT_AUTH_RATE_LIMIT)
        if not within_limit(
            f"invitation-answer:user:{user_id}", count, window, fail_closed=True
        ):
            raise HTTPException(
                status_code=429,
                detail="Too many attempts. Try again later.",
                headers={"Retry-After": str(window)},
            )
        answer = _invitation_hooks["answer_by_code"]
        if answer is None:
            raise HTTPException(status_code=404, detail="Invitation not found")
        fields = body or {}
        return dict(
            answer(
                user_id,
                str(fields.get("invitation_code") or ""),
                str(fields.get("action") or "accept"),
                model_registry,
            )
        )

    @staticmethod
    def _within_reauthentication_threshold(
        user_id: str, session_key: str, model_registry: Any
    ) -> None:
        """The per-user lockout's verdict (auth_lockout, when loaded); a
        refusal revokes the session it was asked from, then is raised."""
        assert_within = lockout_slots.assert_within_threshold.provider
        if assert_within is None:
            return
        try:
            assert_within(user_id, model_registry)
        except HTTPException:
            revoke = _session_hooks["revoke_session_key"]
            if revoke is not None:
                revoke(session_key=session_key, model_registry=model_registry)
                from zephyrex.logic.RequestAuth import forget_session

                forget_session(session_key)
            raise

    @staticmethod
    def _current_password_hash(user_id: str, model_registry: Any) -> Optional[str]:
        """``user_id``'s current password hash; None for a user without a
        password (one created by single sign-on)."""
        CredentialDB = UserCredentialModel.DB(model_registry.DB.manager.Base)
        credential = CredentialDB.get(
            requester_id=user_id,
            model_registry=model_registry,
            user_id=user_id,
            filters=[
                CredentialDB.password_changed_at == None,  # noqa: E711
                CredentialDB.deleted_at == None,  # noqa: E711
            ],
            allow_nonexistent=True,
        )
        return str(credential["password_hash"]) if credential else None

    @staticmethod
    def _password_is_current(user_id: str, password: str, model_registry: Any) -> bool:
        """Whether ``password`` is ``user_id``'s current password. A user
        without one is checked against the dummy hash, so the answer takes as
        long."""
        current_hash = UserManager._current_password_hash(user_id, model_registry)
        matches = password_matches(password or "x", current_hash or _DUMMY_BCRYPT_HASH)
        return bool(password) and matches and current_hash is not None

    @staticmethod
    def _issue_session(
        user: Any,
        model_registry,
        grant_type: Optional[str] | None = None,
        pending_state: Optional[str] | None = None,
    ) -> Any:
        """Persist a fresh session row (when ``auth_session`` is loaded)
        and return a ``SessionModel`` describing it.

        Shared by passwordless grant flows (``login_via_grant``). When
        the extension is not loaded, a typed ``HTTPException(503)``
        surfaces — passwordless grant validators are extension-side and
        cannot meaningfully run without ``auth_session``. An internal
        account is refused (403), whatever the grant says, and so is anyone
        a loaded extension's login check refuses.
        """
        user_id = user.id if hasattr(user, "id") else user["id"]
        refuse_internal_account(user_id)
        run_login_checks(str(user_id), model_registry)
        issue_hook = _session_hooks["issue_session"]
        if issue_hook is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    "auth_session extension not loaded; passwordless grant "
                    "flows require persisted sessions"
                ),
            )
        session_key = issue_hook(
            user_id=user_id,
            model_registry=model_registry,
            expiration_hours=24 * 30,
            device_type="web",
            grant_type=grant_type,
            pending_state=pending_state,
        )
        # Imported here so this module does not import the extension at load.
        from zephyrex.extensions.auth_session.BLL_Session import SessionModel

        now = datetime.now(timezone.utc)
        return SessionModel(
            id=None,
            user_id=user_id,
            session_key=session_key,
            jwt_issued_at=now,
            is_active=True,
            last_activity=now,
            expires_at=now + timedelta(days=30),
            revoked=False,
            trust_score=50,
            requires_verification=False,
            grant_type=grant_type,
            pending_state=pending_state,
        )

    @staticmethod
    def session_token(session: Any, model_registry: Any) -> str:
        """The JWT a client presents for an issued session: ``jti`` is the
        session's key, so revoking the session revokes the token. Grant
        flows (magic link, device pairing) hand this to the client. Its
        ``auth_time`` is the session's ``jwt_issued_at``, the session's last
        proof: its creation for a sign-in, the approver's for a paired
        device."""
        user = UserModel.DB(model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=session.user_id,
            return_type="dto",
            override_dto=UserModel,
        )
        return UserManager.generate_jwt_token(
            user_id=user.id,
            email=user.email,
            timezone_str=user.timezone or "UTC",
            session_key=session.session_key,
            authenticated_at=getattr(session, "jwt_issued_at", None),
        )

    @staticmethod
    def login_via_grant(
        grant_type: str, grant_payload: BaseModel, model_registry=None
    ) -> Any:
        """Dispatch a passwordless grant to its registered validator and
        issue a fresh session bound to the resolved user.

        Extensions register validators via
        ``PasswordlessGrantRegistry.register``. Validator raises any
        domain-specific failure; we wrap the missing-grant case as
        ``InvalidGrantError`` for a typed 401.
        """
        if model_registry is None:
            raise ValueError("model_registry is required for login_via_grant")
        try:
            validator = PasswordlessGrantRegistry.get(grant_type)
        except KeyError as exc:
            raise InvalidGrantError(detail=str(exc))
        user = validator(grant_payload)
        if user is None:
            raise InvalidGrantError(detail="Grant validator returned no user")
        return UserManager._issue_session(
            user=user, model_registry=model_registry, grant_type=grant_type
        )

    def list(self, *args: Any, team_id: Optional[str] = None, **kwargs: Any) -> Any:
        """List users; with ``team_id``, the live members of that team.

        Users have no team column. A team's members are the users with an
        enabled, unexpired, undeleted membership in it, and only for a
        requester who could see them through it: one with a live membership
        in that team or in one of its sub-teams (as the user visibility rule
        reaches up), or ROOT and SYSTEM. Anyone else gets no one, so the
        filter never says who belongs to a team the requester is not in.
        """
        if team_id is not None:
            from zephyrex.database.StaticPermissions import live_team_members_filter

            kwargs["filters"] = [
                *(kwargs.get("filters") or []),
                live_team_members_filter(
                    self.requester.id,
                    str(team_id),
                    self.DB,
                    self.model_registry.DB.manager.Base,
                ),
            ]
        return super().list(*args, **kwargs)

    def get_current_user(self, fields: Optional[List[str]] | None = None):
        """Get the current user's profile, with ``is_root``: whether the
        requester is the ROOT_ID account. It is a UI hint (a client hides
        root-only pages); every root-only route still refuses others itself."""
        from zephyrex.database.StaticPermissions import is_root_id

        wants_root = fields is None or "is_root" in fields
        if fields is not None:
            fields = [name for name in fields if name != "is_root"] or None
        user = self.get(id=self.requester.id, fields=fields)
        profile = user.model_dump() if hasattr(user, "model_dump") else user
        if wants_root and isinstance(profile, dict):
            profile["is_root"] = is_root_id(str(self.requester.id))
        if isinstance(profile, dict) and "email_verified_at" in profile:
            profile["email_verified"] = profile["email_verified_at"] is not None
        return profile

    def update_current_user(self, body: Dict[str, Any]):
        """Update the current user's profile. The path names no record, so
        the request's If-Match is bound to the requester's own row here."""
        user_data = dict(body.get("user", {}))
        # The caller is the target; identity and audit fields in the body are
        # never theirs to set (and ``id`` would collide with the target id).
        self._strip_server_controlled_fields(user_data)
        with expect_route_record(self, self.requester.id):
            updated_user = self.update(id=self.requester.id, **user_data)
        if hasattr(updated_user, "model_dump"):
            return updated_user.model_dump()
        return updated_user

    def delete(self, id: str | None = None):
        """Override delete to handle special self-deletion logic. ``DELETE
        /v1/user`` names no record in its path, so the request's If-Match
        is bound to the requester's own row here."""
        from zephyrex.logic.BLL_Auth.account_deletion import account_deleted

        target_id = id or self.requester.id
        current_model = self.Model.DB(self.model_registry.DB.manager.Base)

        if target_id == self.requester.id:
            with expect_route_record(self, self.requester.id):
                deleted_user = current_model.delete(
                    requester_id=self.requester.id,
                    model_registry=self.model_registry,
                    filters=[
                        current_model.id == self.requester.id,
                        current_model.deleted_at == None,
                    ],
                )
        elif server_side(self.requester.id):
            # Server-side deletion (SCIM deprovisioning, admin tooling): ROOT
            # or SYSTEM deletes any account through the same path.
            deleted_user = current_model.delete(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                filters=[
                    current_model.id == target_id,
                    current_model.deleted_at == None,
                ],
            )
        else:
            raise HTTPException(
                status_code=403, detail="A user can delete only their own account"
            )
        account_deleted(target_id, self.model_registry)
        return deleted_user

    def delete_account(
        self, id: str | None = None, response: Optional[Response] = None
    ) -> Dict[str, Any]:
        """Delete the account (:meth:`delete`, the requester's own unless a
        server-side caller names another), and say what retention keeps of
        its data: ``{"retained": {eraser: due}}``, ``due`` an aware UTC time
        or ``"forever"``. ``DELETE /v1/user`` answers it.

        A user deleting their own account is signed out as a logout signs
        out: the deletion revokes the sessions, and ``response`` expires the
        session and CSRF cookies. A server-side caller deleting another
        account keeps its own cookies."""
        target_id = id or self.requester.id
        self.delete(id=id)
        if response is not None and target_id == self.requester.id:
            clear_session_cookies(response)
        return {"retained": self.retained_after_deletion(target_id)}

    def retained_after_deletion(self, user_id: str) -> Dict[str, Retained]:
        """What retention keeps of deleted ``user_id``'s data, eraser -> when
        it goes. Read after the deletion commits: the deletion records it.

        Only what the retention policy keeps back is named. A legal hold
        keeps back every eraser, but a deleted user is never told of a hold,
        so what it alone keeps is left out, and a held user's answer is the
        one an unheld user's would be. With ``PRIVACY_ERASURE=off`` nothing
        is erased (nor recorded): every data eraser the app loaded is kept
        for good, read from the eraser registry the erasure report is built
        from. Empty without the privacy extension."""
        loaded = self.model_registry.loaded_extension_names()
        if "privacy" not in loaded:
            return {}
        from zephyrex.extensions.privacy.BLL_Retention import retained_for
        from zephyrex.extensions.privacy.Erasure import (
            registered_erasers,
            sign_in_erasers,
        )
        from zephyrex.extensions.privacy.Retention import (
            OFF,
            erasure_mode,
            retention_for,
        )

        if erasure_mode() == OFF:
            signing_out = set(sign_in_erasers())
            return {
                name: "forever"
                for name in registered_erasers()
                if name in loaded and name not in signing_out
            }
        return {
            eraser: cast(Retained, due)
            for eraser, due in retained_for(user_id, self.model_registry).items()
            if retention_for(eraser, user_id) is not None
        }

    def change_password(self, body: Dict[str, Any]):
        """Change the current user's password. The change is the account's
        but writes its credentials, so the request's If-Match is checked
        against the requester's own users row before anything is written."""
        current_password = body.get("current_password")
        new_password = body.get("new_password")
        check_route_record(self, self.requester.id)
        return self.credentials.change_password(
            user_id=self.requester.id,
            current_password=current_password,
            new_password=new_password,
        )

    @custom_route(
        method="GET",
        path="/password-policy",
        output_model=PasswordPolicy,
        authentication_type="none",
        # Read before a session exists, over REST; GraphQL keeps password
        # types out of its schema.
        expose_in=(ExposeIn.REST,),
        summary="The password rule register and change-password enforce",
    )
    def password_policy_route(self) -> PasswordPolicy:
        """Public, so a registration form can check before submitting."""
        return PASSWORD_POLICY

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    @static_route("", method="POST", auth_type=AuthType.NONE, status_code=201)
    def register_route(
        registration_data: dict,
        model_registry: Any,
        request: Request | None = None,
        authorization: Optional[str] | None = None,
    ) -> Any:
        """POST /v1/user — ``register``, answering the user, with each loaded
        extension's addition (``register_registration_extra``) beside its
        fields. Without any the answer is the user alone."""
        user = UserManager.register(
            registration_data,
            model_registry,
            request=request,
            authorization=authorization,
        )
        extras = registration_extras(str(user.id), model_registry)
        if not extras:
            return user
        return {**jsonable_encoder(user), **extras}

    @staticmethod
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def register(
        registration_data: dict,
        model_registry,
        request: Request | None = None,
        authorization: Optional[str] | None = None,
    ) -> "UserModel":
        """
        Register a new user with the provided data.
        Handles validation, creation, metadata, credentials, and invitation acceptance.
        Accepts either email+password in body OR Basic Auth header (mutually exclusive).
        """
        if model_registry is None:
            raise ValueError("model_registry is required for register")

        # Strip server-controlled audit/identity fields via the base SSOT so a
        # registering client cannot spoof their `id`, `created_by_user_id`, or
        # audit timestamps — the same set create()/update() enforce. Adding a
        # field to AbstractBLLManager._SERVER_CONTROLLED_AUDIT_FIELDS now covers
        # register too, instead of leaving this stale copy behind.
        if isinstance(registration_data, dict):
            UserManager._strip_server_controlled_fields(registration_data)

        # Check registration mode
        from zephyrex.lib.Environment import settings

        if settings.REGISTRATION_MODE == "closed":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User registration is currently closed",
            )
        elif settings.REGISTRATION_MODE == "invite":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User registration requires an invitation",
            )
        elif settings.REGISTRATION_MODE == "sso":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Accounts are created by signing in with single sign-on",
            )

        # JSON that does not parse is answered 400 before this runs (the
        # app's handler); what arrives here parsed, and is held to its shape.
        if registration_data is None:
            raise field_error(("body",), "A registration has a body", MISSING)
        if not isinstance(registration_data, dict):
            raise field_error(
                ("body",),
                f"A registration is an object, not {type(registration_data).__name__}",
                "dict_type",
            )
        if len(registration_data) == 0:
            raise field_error(("body",), "A registration has fields", MISSING)

        # Keys or values no registration form sends
        suspicious_patterns = [
            # Look for keys that don't look like normal field names
            any(not isinstance(key, str) for key in registration_data.keys()),
            # Look for values that might indicate parsing errors
            any(
                isinstance(value, str) and len(value) > 1000
                for value in registration_data.values()
            ),
            # Look for completely non-sensical data
            any(key.startswith("__") for key in registration_data.keys()),
        ]

        if any(suspicious_patterns):
            raise field_error(
                ("body",), "A registration has unexpected keys or over-long values"
            )

        root_id = env("ROOT_ID")

        # Handle Basic Auth header if provided
        email_from_header = None
        password_from_header = None
        if authorization and authorization.startswith("Basic "):
            email_from_header, password_from_header = UserManager._decode_basic_auth(
                authorization
            )

        # Extract fields from body
        email_from_body = registration_data.get("email")
        password_from_body = registration_data.get("password")

        # Validate mutual exclusivity
        if (email_from_body or password_from_body) and (
            email_from_header or password_from_header
        ):
            raise HTTPException(
                status_code=400,
                detail="Cannot provide credentials in both body and Authorization header. Use one method only.",
            )

        # Use credentials from appropriate source
        if email_from_header and password_from_header:
            email = email_from_header
            password = password_from_header
            # Remove email/password from registration_data if they exist
            registration_data.pop("email", None)
            registration_data.pop("password", None)
            # Add email to registration_data for user creation
            registration_data["email"] = email
        else:
            email = email_from_body  # type: ignore[assignment]
            password = password_from_body  # type: ignore[assignment]

        if email:
            email = UserManager._normalize_identifier(email)
            registration_data["email"] = email
        # Stored normalized, as login matches it.
        if isinstance(registration_data.get("username"), str):
            registration_data["username"] = (
                UserManager._normalize_identifier(registration_data["username"]) or None
            )

        # Extract invitation fields
        invitation_code = registration_data.pop("invitation_code", None)
        invitation_id = registration_data.pop("invitation_id", None)
        invitation_details = None

        # Create a temporary entity for validation
        # Checked before the user row exists: a refused password must not
        # leave an account with no credential behind.
        UserManager._validated_account(
            registration_data, password, model_registry, password_required=True
        )

        # Handle invitation acceptance scenarios via the auth_invitations
        # extension hooks. When the extension is not loaded, both branches
        # silently fall through with `invitation_details = None`.
        if invitation_id:
            lookup = _invitation_hooks["lookup_by_id"]
            if lookup is None:
                logger.debug(
                    "Invitation ID supplied but auth_invitations extension is not "
                    "loaded; skipping invitation handling."
                )
                invitation_details = None
            else:
                try:
                    invitation_details = lookup(invitation_id, model_registry)
                    if invitation_details is None:
                        logger.warning(
                            f"Invalid or expired invitation ID during user "
                            f"registration: {invitation_id}"
                        )
                except Exception as e:
                    logger.error(
                        f"Error validating invitation ID during user registration: {str(e)}"
                    )
                    invitation_details = None
        elif invitation_code:
            lookup = _invitation_hooks["lookup_by_code"]
            if lookup is None:
                logger.debug(
                    "Invitation code supplied but auth_invitations extension is "
                    "not loaded; skipping invitation handling."
                )
                invitation_details = None
            else:
                try:
                    invitation_details = lookup(invitation_code, model_registry)
                    if invitation_details is None:
                        logger.warning(
                            f"Invalid or expired invitation code during user "
                            f"registration: {invitation_code}"
                        )
                except Exception as e:
                    logger.error(
                        f"Error validating invitation code during user registration: {str(e)}"
                    )
                    invitation_details = None

        # Separate model fields from metadata fields
        metadata_fields = {}
        model_fields = {}

        # A users column outside REGISTRATION_FIELDS (active, mfa_count, the
        # payment customer link) is the server's to write, never the
        # registrant's: refused here, so it reaches neither the row nor, as a
        # look-alike, the metadata.
        user_columns = UserModel.DB(model_registry.DB.manager.Base).__table__.columns
        server_set = sorted(
            key
            for key in registration_data
            if key in user_columns and key not in REGISTRATION_FIELDS
        )
        if server_set:
            raise HTTPException(
                status_code=422,
                detail=f"Not settable at registration: {server_set}",
            )

        for key, value in registration_data.items():
            if key in REGISTRATION_FIELDS:
                model_fields[key] = value
            else:
                metadata_fields[key] = value

        # M-4: Reject unknown fields unless the deployment explicitly opts in
        # to storing arbitrary registration metadata via
        # ACCEPT_REGISTRATION_METADATA=true. Fields starting with '_' are
        # internal markers (e.g. _test_password) and are silently dropped.
        metadata_fields = {
            k: v for k, v in metadata_fields.items() if not k.startswith("_")
        }
        if metadata_fields and env("ACCEPT_REGISTRATION_METADATA").lower() != "true":
            raise HTTPException(
                status_code=422,
                detail=f"Unknown fields: {list(metadata_fields.keys())}",
            )

        # Remove processed fields from model_fields
        model_fields.pop("password", None)
        model_fields.pop("invitation_code", None)
        model_fields.pop("invitation_id", None)

        # Debug logging
        logger.debug(f"UserManager.register: invitation_details = {invitation_details}")
        if invitation_details:
            logger.debug(
                f"UserManager.register: Processing invitation with team_id={invitation_details.get('team_id')}, role_id={invitation_details.get('role_id')}"
            )

        user = UserManager._store_account(model_fields, password, model_registry)

        # Create metadata if provided (via metadata extension hook).
        if metadata_fields and user:
            create_meta = _metadata_hooks["create_user_metadata"]
            if create_meta is None:
                logger.warning(
                    "Registration metadata fields provided but `metadata` "
                    "extension is not loaded; skipping persistence of: %s",
                    list(metadata_fields.keys()),
                )
            else:
                for key, value in metadata_fields.items():
                    create_meta(
                        user.id,
                        key,
                        value,
                        model_registry,
                        requester_id=root_id,
                    )

        # Handle invitation acceptance via the auth_invitations extension
        # (Scope #4). The `apply_to_user` hook runs the entire invitee +
        # user-team sync — core no longer reaches into Invitation/Invitee.
        if invitation_details:
            apply_invitation = _invitation_hooks["apply_to_user"]
            if apply_invitation is None:
                logger.debug(
                    "invitation_details present but auth_invitations extension is "
                    "not loaded; skipping team-membership reconciliation."
                )
            else:
                try:
                    apply_invitation(invitation_details, user.id, model_registry)
                except Exception as e:
                    logger.error(
                        f"auth_invitations.apply_to_user failed for user "
                        f"{user.id}: {e}",
                        exc_info=True,
                    )

                # Mirror invitation provenance into user metadata when both
                # extensions are loaded.
                create_meta = _metadata_hooks["create_user_metadata"]
                if create_meta is not None:
                    create_meta(
                        user.id,
                        "invitation_accepted",
                        "true",
                        model_registry,
                        requester_id=root_id,
                    )
                    if invitation_details.get("code"):
                        create_meta(
                            user.id,
                            "invitation_code",
                            invitation_details["code"],
                            model_registry,
                            requester_id=root_id,
                        )
                    if invitation_details.get("team_id"):
                        create_meta(
                            user.id,
                            "invitation_team_id",
                            str(invitation_details["team_id"]),
                            model_registry,
                            requester_id=root_id,
                        )

                logger.debug(
                    f"User {user.id} successfully accepted invitation "
                    f"{invitation_details.get('code')} during registration"
                )

        return user

    def list_invitations_for_user(self) -> Dict[str, List[Dict[str, Any]]]:
        """Invitations awaiting the caller's answer (see the auth_invitations
        ``pending_invitations_for_user`` hook); none without the extension.
        Direct invitations also carry the caller as ``user``."""
        pending_for = _invitation_hooks["pending_invitations_for_user"]
        if pending_for is None:
            return {"invitations": []}
        user = self.get(id=self.requester.id)
        invitations = pending_for(user.id, user.email, self.model_registry)
        for invitation in invitations:
            if invitation["user_id"] == user.id:
                invitation["user"] = user
        return {"invitations": invitations}


class UserCredentialModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["UserCredentialManager"]] = None  # type: ignore[assignment]
    password_hash: Optional[str] = Field(
        None, description="Hashed password", exclude=True
    )
    password_salt: Optional[str] = Field(
        None, description="Salt used for hashing the password", exclude=True
    )
    password_changed_at: Optional[datetime] = Field(
        None, description="When password was changed; null indicates current password"
    )

    # Database metadata for SQLAlchemy generation
    table_comment: ClassVar[str] = (
        "Stores user password hashes and tracks password change history"
    )

    class Create(BaseModel, UserModel.Reference.ID):
        password_hash: Optional[str]

    class CreateRaw(BaseModel, UserModel.Reference.ID):
        password: str = Field(None, description="New password (will be hashed)")  # type: ignore[assignment]

    class Update(BaseModel):
        # This model and entity should not be manually updatable, only via the User password change function.
        # However, we need to allow updating the password_changed_at field for tests
        password_changed_at: Optional[datetime] | None = None

    class Search(ApplicationModel.Search, UserModel.Reference.ID.Search):
        password_changed_at: Optional[DateSearchModel] | None = None


class UserCredentialManager(AbstractBLLManager, RouterMixin):
    _model = UserCredentialModel
    # No REST or GraphQL CRUD (GraphQL follows this list): a credential row
    # holds the password hash and salt. Unset, it served all of
    # /v1/user_credential and its GraphQL fields, so a signed-in user could
    # read password_hash. A password is set and changed through the user
    # routes, and in-process (CLI, SCIM, LDAP, erasure) through this manager.
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    def create(self, **kwargs):
        """Create new user credentials (password)"""
        enforce_password_policy(kwargs.get("password"))
        UserCredentialModel.DB(self.model_registry.DB.manager.Base).update(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            filters=[
                UserCredentialModel.DB(self.model_registry.DB.manager.Base).user_id
                == kwargs.get("user_id"),
                UserCredentialModel.DB(
                    self.model_registry.DB.manager.Base
                ).password_changed_at
                == None,
                UserCredentialModel.DB(self.model_registry.DB.manager.Base).deleted_at
                == None,
                UserCredentialModel.DB(
                    self.model_registry.DB.manager.Base
                ).created_by_user_id
                == kwargs.get("user_id"),
            ],
            new_properties={"password_changed_at": datetime.now(timezone.utc)},
            allow_nonexistent=True,  # Skip if no previous password exists
        )
        salt = bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
        password_hash = bcrypt.hashpw(kwargs.pop("password").encode(), salt).decode()

        return super().create(
            password_hash=password_hash, password_salt=salt.decode(), **kwargs
        )

    def update(self, id: str, **kwargs):
        """Update user credentials (password)"""
        if "password" in kwargs:
            enforce_password_policy(kwargs["password"])
            # Get the credential we're updating
            credential = UserCredentialModel.DB(
                self.model_registry.DB.manager.Base
            ).get(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=id,
            )

            # If this is the current password (password_changed_at is None)
            if credential.password_changed_at is None:
                # Create a new credential record instead of updating
                return self.create(
                    user_id=credential.user_id, password=kwargs.pop("password")
                )
            else:
                # Otherwise, just update this old password record
                password = kwargs.pop("password")
                salt = bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
                kwargs["password_hash"] = bcrypt.hashpw(
                    password.encode(), salt
                ).decode()
                kwargs["password_salt"] = salt.decode()

        return super().update(id, **kwargs)

    def change_password(
        self,
        user_id: str,
        current_password: Optional[str],
        new_password: Optional[str],
    ) -> Dict[str, str]:
        """Change a user's password with verification"""
        # Validate inputs up-front so a missing or weak password fails
        # cleanly with 422/401 rather than crashing inside bcrypt.
        if current_password is None or not isinstance(current_password, str):
            raise HTTPException(status_code=422, detail="current_password is required")
        enforce_password_policy(new_password)

        # Find current active credential
        credentials = UserCredentialModel.DB(self.model_registry.DB.manager.Base).list(
            requester_id=user_id or env("ROOT_ID"),
            model_registry=self.model_registry,
            user_id=user_id,
            filters=[
                UserCredentialModel.DB(
                    self.model_registry.DB.manager.Base
                ).password_changed_at
                == None,
                UserCredentialModel.DB(self.model_registry.DB.manager.Base).deleted_at
                == None,
            ],
        )

        if not credentials:
            raise HTTPException(status_code=404, detail="User credentials not found")

        credential = credentials[0]

        # Handle both dictionary and object return types
        password_hash = (
            credential["password_hash"]
            if isinstance(credential, dict)
            else credential.password_hash
        )

        # Verify current password
        if not password_matches(current_password, password_hash):
            raise HTTPException(status_code=401, detail="Current password is incorrect")

        # Mark the current password as changed
        credential_id = (
            credential["id"] if isinstance(credential, dict) else credential.id
        )

        # Create a temporary manager with ROOT credentials for the update operation
        # since the credential might have been created by ROOT
        with UserCredentialManager(
            requester_id=env("ROOT_ID"), model_registry=self.model_registry
        ) as root_manager:
            # Update existing credential
            root_manager.update(
                id=credential_id, password_changed_at=datetime.now(timezone.utc)
            )

        # Determine who should be the requester for the new credential
        # If the requester is the same as the user whose password is being changed,
        # then the user is changing their own password
        # Otherwise, the requester (e.g., root) is changing someone else's password
        if self.requester.id == user_id:
            # User is changing their own password
            with UserCredentialManager(
                requester_id=user_id, model_registry=self.model_registry
            ) as user_manager:
                user_manager.create(user_id=user_id, password=new_password)
        else:
            # Someone else (like root) is changing the user's password
            self.create(user_id=user_id, password=new_password)

        return {"message": "Password changed successfully"}


UserModel.Manager = UserManager
UserCredentialModel.Manager = UserCredentialManager

register_reauthentication_source(
    "password",
    lambda user_id, model_registry: (
        UserManager._current_password_hash(user_id, model_registry) is not None
    ),
)

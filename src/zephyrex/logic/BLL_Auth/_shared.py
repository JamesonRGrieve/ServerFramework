# SPDX-License-Identifier: AGPL-3.0-or-later
import base64 as _b64
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)

if TYPE_CHECKING:
    from zephyrex.logic.BLL_Auth.user import UserModel

import bcrypt
from fastapi import HTTPException

from pydantic import BaseModel, ConfigDict, Field


def _validate_team_name(v):
    if v is not None:
        v = v.strip()
        if not v:
            raise ValueError("Team name cannot be empty")
    return v


from zephyrex.database.HookRegistries import (
    _acl_hooks as _acl_hooks,
    _invitation_hooks as _invitation_hooks,
    register_acl_hooks as register_acl_hooks,
    register_invitation_hooks as register_invitation_hooks,
)
from zephyrex.database.StaticPermissions import is_any_internal_id
from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.ExtensionSlot import ExtensionSlot, ExtensionSlots
from zephyrex.lib.Environment import env

# Resolve _BCRYPT_ROUNDS from env now that the import is available.
# Using gensalt() without a rounds argument leaves the cost at whatever the
# installed bcrypt's default is, which has shifted across library versions
# and is invisible to operators. Configurable via BCRYPT_ROUNDS (default 12).
_BCRYPT_ROUNDS = int(env("BCRYPT_ROUNDS"))
_DUMMY_BCRYPT_HASH = bcrypt.hashpw(
    b"timing-equalization-dummy", bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
)


class InvalidGrantError(HTTPException):
    """Raised when a passwordless grant cannot be validated or no validator
    is registered for the requested grant_type."""

    def __init__(self, detail: str = "Invalid grant") -> None:
        super().__init__(status_code=401, detail=detail)


class PendingSessionError(HTTPException):
    """Raised when an authenticated request hits a session that is still in
    the ``awaiting_approval`` pending state (Item 59 cross-device pairing)."""

    def __init__(
        self, detail: str = "Session is awaiting approval and cannot be used"
    ) -> None:
        super().__init__(status_code=401, detail=detail)


class OneTimeTokenMixin(BaseModel):
    """Reusable primitive for short-lived, single-use tokens hashed at rest.

    Captures the recovery-code shape (see ``MultifactorRecoveryCodeModel`` —
    next consumer) so passwordless extensions (magic-link Item 58, device
    pairing Item 59) can share one verified implementation.
    """

    code_hash: str = Field(..., description="bcrypt hash of the raw code", exclude=True)
    code_salt: str = Field(
        ..., description="Salt used when hashing the code", exclude=True
    )
    # H-5 — indexable HMAC fingerprint of the raw code so verify-time
    # lookup is a single indexed row read instead of a bcrypt-against-
    # every-unused-token loop. The bcrypt comparison still runs to
    # constant-time-confirm the match; the fingerprint just narrows the
    # candidate set to exactly one row (or zero).
    code_fingerprint: Optional[str] = Field(
        None,
        description=(
            "HMAC-SHA256(FRAMEWORK_FERNET_KEY or JWT_SECRET, raw_code) hex. "
            "Indexed; replaces the unbounded bcrypt-loop verify."
        ),
        exclude=True,
    )
    expires_at: datetime = Field(..., description="UTC expiry timestamp")
    is_used: bool = Field(False, description="Whether this token has been redeemed")
    used_at: Optional[datetime] = Field(
        None, description="When this token was redeemed, if any"
    )
    created_ip: Optional[str] = Field(
        None, description="IP address that generated the token"
    )

    @staticmethod
    def fingerprint(raw_code: str) -> str:
        """HMAC fingerprint used for indexed token lookup (H-5).

        Keyed on FRAMEWORK_FERNET_KEY when set, falling back to
        JWT_SECRET. Both rotate independently of token issuance, so we
        accept that fingerprints become invalid on key rotation — that is
        the expected blast radius (re-issue outstanding tokens) rather
        than the alternative of a static unkeyed hash that lets anyone
        with read access to the table validate tokens offline.
        """
        import hashlib

        key_material: str = env("FRAMEWORK_FERNET_KEY") or env("JWT_SECRET") or ""
        if not key_material:
            raise ValueError(
                "Cannot compute HMAC fingerprint: neither "
                "FRAMEWORK_FERNET_KEY nor JWT_SECRET is set"
            )
        return hmac.new(
            key_material.encode("utf-8"), raw_code.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def verify(self, submitted_code: str) -> bool:
        """Constant-time verification of a submitted raw code."""
        try:
            computed = bcrypt.hashpw(
                submitted_code.encode(), self.code_salt.encode()
            ).decode()
        except Exception:
            return False
        return hmac.compare_digest(computed, self.code_hash)

    def mark_used(self) -> None:
        self.is_used = True
        self.used_at = datetime.now(timezone.utc)

    @classmethod
    def generate(cls, ttl_minutes: int) -> Tuple[str, "OneTimeTokenMixin"]:
        """Generate 256 bits of entropy, return ``(raw_code, instance)``.

        The raw code is base64url-encoded for URL safety; only the bcrypt
        hash, salt, and fingerprint are persisted. They are write-only
        (``exclude=True``): read them by attribute, as the callers that
        store them do; a ``.model_dump()`` leaves them out.
        """
        raw_bytes = secrets.token_bytes(32)
        raw_code = _b64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
        salt = bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
        code_hash = bcrypt.hashpw(raw_code.encode(), salt).decode()
        instance = cls(
            code_hash=code_hash,
            code_salt=salt.decode(),
            code_fingerprint=cls.fingerprint(raw_code),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes),
            is_used=False,
            used_at=None,
            created_ip=None,
        )
        return raw_code, instance

    @classmethod
    def resolve(
        cls,
        db_class: Any,
        list_candidates: Callable[[List[Any]], Any],
        raw_token: str,
        *,
        extra_filters: Sequence[Any] = (),
    ) -> Any:
        """Resolve ``raw_token`` to its single live one-time-token row.

        Encapsulates the shared ``fingerprint-narrow -> expiry gate ->
        constant-time bcrypt confirm`` lookup that magic-link (Item 58) and
        device pairing (Item 59) both re-derived. Returns the one unused,
        unexpired row whose bcrypt hash authoritatively matches ``raw_token``,
        or ``None`` when nothing matches.

        - ``db_class`` supplies the ``is_used`` / ``code_fingerprint`` columns
          for the base filter (the H-5 indexed narrow that replaced the
          bcrypt-against-every-unused-token loop).
        - ``list_candidates`` runs the concrete ``.list`` query for a supplied
          ``filters`` list, closing over the caller's ``requester_id``,
          ``model_registry``, and ``override_dto``.
        - ``extra_filters`` are appended to the base filter (e.g. magic-link's
          optional ``requested_email`` narrow).

        Single-use is enforced on the read side by the ``is_used == False``
        base filter; the caller marks the returned row used after resolving.
        Rows with a NULL ``code_fingerprint`` never match the ``== fingerprint``
        predicate, so they are excluded exactly as the inlined copies did.
        """
        fingerprint = cls.fingerprint(raw_token)
        filters: List[Any] = [
            db_class.is_used == False,  # noqa: E712
            db_class.code_fingerprint == fingerprint,
            *extra_filters,
        ]
        # The callers read as ROOT, which sees soft-deleted rows: a deleted
        # token, used or not, never authenticates.
        if hasattr(db_class, "deleted_at"):
            filters.append(db_class.deleted_at.is_(None))
        candidates = list_candidates(filters) or []
        now = datetime.now(timezone.utc)
        for candidate in candidates:
            expires_at = candidate.expires_at
            if expires_at:
                expires_at = ensure_utc(expires_at)
            if expires_at < now:
                continue
            # Constant-time bcrypt confirm — the fingerprint narrows the
            # candidate set to ~1 row; bcrypt is the authoritative match.
            if candidate.verify(raw_token):
                return candidate
        return None


class PasswordlessGrantRegistry:
    """Process-global registry of passwordless grant validators.

    Extensions (e.g. ``EXT_Auth_MagicLink``, ``EXT_Auth_DevicePairing``)
    populate this at load time with a callable that maps a grant payload to
    the resolved ``UserModel``. ``UserManager.login_via_grant`` dispatches
    here without knowing the grant kinds.

    Each validator takes its own grant's payload model, so validators are
    typed by their result only: the grant type selects the payload.
    """

    _validators: ClassVar[Dict[str, Callable[..., "UserModel"]]] = {}

    @classmethod
    def register(cls, grant_type: str, validator: Callable[..., "UserModel"]) -> None:
        cls._validators[grant_type] = validator

    @classmethod
    def get(cls, grant_type: str) -> Callable[..., "UserModel"]:
        if grant_type not in cls._validators:
            raise KeyError(
                f"No passwordless grant validator registered for grant_type={grant_type!r}"
            )
        return cls._validators[grant_type]

    @classmethod
    def list_grant_types(cls) -> List[str]:
        return list(cls._validators.keys())


class UserIdGrantPayload(BaseModel):
    """Typed payload shared by every passwordless grant validator.

    Carries the resolved ``user_id`` plus the ``model_registry`` needed to look
    the user up on dispatch, so the validator recovers the registry without a
    thread-local or post-load monkey-patch. Magic-link (Item 58) and device
    pairing (Item 59) pass this identical shape into
    ``UserManager.login_via_grant``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    user_id: str
    model_registry: Any = None


def make_user_id_grant_validator(
    label: str, *, subject: Optional[str] = None
) -> Callable[["UserIdGrantPayload"], "UserModel"]:
    """Build a passwordless-grant validator resolving a ``UserIdGrantPayload``
    to its live ``UserModel``.

    ``label`` names the grant in the "missing model_registry" error; ``subject``
    (defaulting to ``label``) names the principal in the "user no longer exists"
    error — device pairing surfaces its principal as ``"Approver"`` while its
    payload error still reads ``"Device-pairing"``, so the two stay separable
    and byte-identical to the pre-consolidation messages.

    The returned validator raises ``InvalidGrantError`` when the registry is
    absent or the ``user_id`` no longer resolves to a live user: one not
    deleted and not disabled, so an outstanding magic link or device pairing
    signs no one in once its user is gone or switched off.
    """
    principal = subject or label

    def _validator(payload: "UserIdGrantPayload") -> "UserModel":
        if payload.model_registry is None:
            raise InvalidGrantError(
                detail=f"{label} grant payload missing model_registry"
            )
        from zephyrex.logic.BLL_Auth.user import UserModel

        from zephyrex.logic.RootAccess import live_row

        user = live_row(
            UserModel,
            payload.model_registry,
            where=lambda db: [db.id == payload.user_id, db.active == True],
        )
        if user is None:
            raise InvalidGrantError(detail=f"{principal} user no longer exists")
        return user

    return _validator


# Hook callables — populated by extensions at registration time. None when
# the extension isn't loaded; core code falls back to a safe default.
class LockoutSlots:
    """The auth_lockout extension's per-user lockout, when it is loaded.

    - ``assert_within_threshold(user_id, model_registry)``: raises (429)
      when the user has failed too often; answers nothing otherwise.
    - ``record_failure(user_id, ip_address, model_registry)``: counts one
      failed sign-in.
    - ``manager_factory(*, requester_id, target_id, model_registry)``: the
      failed-login records' manager."""

    def __init__(self) -> None:
        self.assert_within_threshold: ExtensionSlot[[str, Any], None] = ExtensionSlot(
            "auth_lockout.assert_within_threshold"
        )
        self.record_failure: ExtensionSlot[[str, Optional[str], Any], None] = (
            ExtensionSlot("auth_lockout.record_failure")
        )
        self.manager_factory: ExtensionSlot[..., Any] = ExtensionSlot(
            "auth_lockout.manager_factory"
        )

    def all(self) -> Dict[str, ExtensionSlot[..., Any]]:
        return {
            "assert_within_threshold": self.assert_within_threshold,
            "record_failure": self.record_failure,
            "manager_factory": self.manager_factory,
        }


lockout_slots = LockoutSlots()


def register_lockout_hooks(
    *,
    assert_within_threshold=None,
    record_failure=None,
    manager_factory=None,
) -> None:
    """Called when `auth_lockout.BLL_Lockout` is imported."""
    if assert_within_threshold is not None:
        lockout_slots.assert_within_threshold.register(assert_within_threshold)
    if record_failure is not None:
        lockout_slots.record_failure.register(record_failure)
    if manager_factory is not None:
        lockout_slots.manager_factory.register(manager_factory)


# auth_session extension hooks — populated when ``auth_session.BLL_Session`` is
# imported. When
# the extension is not loaded, ``issue_session`` returns a fresh key without
# persistence (token is stateless), ``enforce_not_revoked`` is a no-op once
# ``jti`` is present (see ``_enforce_session_not_revoked``), and
# ``manager_factory``/``revoke_user_sessions`` raise 503 because the
# per-user session surface is genuinely unavailable.
_session_hooks: dict = {
    "issue_session": None,  # (*, user_id, model_registry, expiration_hours, device_type, grant_type, pending_state) -> session_key
    "enforce_not_revoked": None,  # (payload, model_registry, db) -> None | raises
    "manager_factory": None,  # (*, requester_id, target_id, target_team_id, model_registry) -> manager
    "revoke_user_sessions": None,  # (*, user_id, requester_id, model_registry) -> int
    "revoke_session_key": None,  # (*, session_key, model_registry) -> None
    "renew_session": None,  # (*, session_key, user_id, model_registry) -> bool
}


def register_session_hooks(
    *,
    issue_session=None,
    enforce_not_revoked=None,
    manager_factory=None,
    revoke_user_sessions=None,
    revoke_session_key=None,
    renew_session=None,
) -> None:
    """Called when ``auth_session.BLL_Session`` is imported.

    Each argument is optional — operators can swap individual hook
    implementations (e.g. for testing) without re-registering the others.
    """
    for name, fn in (
        ("issue_session", issue_session),
        ("enforce_not_revoked", enforce_not_revoked),
        ("manager_factory", manager_factory),
        ("revoke_user_sessions", revoke_user_sessions),
        ("revoke_session_key", revoke_session_key),
        ("renew_session", renew_session),
    ):
        if fn is not None:
            _session_hooks[name] = fn


def require_team_membership(
    requester_id: str, team_id: str, model_registry: Any
) -> None:
    """Raise 403 unless ``requester_id`` is ROOT_ID or holds a live
    membership of ``team_id``: enabled, not deleted, not expired, in a team
    that is not deleted. A membership that fails any of these grants
    nothing, as in StaticPermissions (#279).

    The shared gate for managers that let a caller scope a record to a team:
    naming a team the caller does not belong to would plant data in (or mint
    credentials for) a tenant they have no standing in.
    """
    from zephyrex.database.StaticPermissions import is_root_id
    from zephyrex.logic.BLL_Auth.team_authority import live_membership_role

    if is_root_id(requester_id):
        return
    if live_membership_role(requester_id, team_id, model_registry) is None:
        raise HTTPException(
            status_code=403, detail="Caller is not a member of the target team"
        )


# auth_api_keys extension hooks — populated when the extension's BLL module is
# imported. ``UserManager.auth`` consults ``resolve_principal`` after the three
# env-configured keys (ROOT/SYSTEM/TEMPLATE) fail to match, so keys issued by
# the extension authenticate requests without core importing the extension.
# When the extension is not loaded, only the env keys authenticate.
resolve_api_key_principal_slot: ExtensionSlot[[str, Any], Optional[str]] = (
    ExtensionSlot("auth_api_keys.resolve_principal")
)


def register_api_key_hooks(
    *,
    resolve_principal: Optional[Callable[[str, Any], Optional[str]]] = None,
) -> None:
    """Called by the ``auth_api_keys`` extension when its BLL module loads.

    ``resolve_principal(raw_key, model_registry)`` returns the ``user_id``
    an issued key authenticates as, or ``None`` when the key is unknown,
    revoked, or expired. A key issued without a ``user_id`` (a team-only
    key) authenticates no user, so the resolver returns ``None`` for it:
    a request carrying such a key is rejected like any other unknown
    credential rather than being bound to an arbitrary principal.
    """
    if resolve_principal is not None:
        resolve_api_key_principal_slot.register(resolve_principal)


MFALoginMethods = Callable[[str, Any], List[Dict[str, str]]]
MFACodeVerifier = Callable[[str, str, Any], bool]


@dataclass(frozen=True)
class MFAMethodSource:
    """One extension's second factors.

    ``login_methods(user_id, model_registry)`` lists the user's usable
    methods as ``{"id", "method_type"}``. ``verify_login_code(user_id, code,
    model_registry)`` says whether ``code`` is a current one, for a factor
    the user types (TOTP, a recovery code). A source without it, such as a
    security key, answers the challenge at its own route.
    """

    login_methods: MFALoginMethods
    verify_login_code: Optional[MFACodeVerifier] = None


# Second-factor sources by name, registered when each contributing
# extension's BLL module is imported (auth_mfa, webauthn_consumer). Without
# any, no user has a second factor and login is a single step.
# How a user can prove themselves again inside their session (step-up): each
# source answers one key of ``sign_in_methods``. Core answers "password";
# webauthn_consumer "passkey"; oauth_consumer "oauth" and saml_consumer
# "saml", the providers the user is linked through.
ReauthenticationSource = Callable[[str, Any], Any]
_reauthentication_sources: ExtensionSlots[[str, Any], Any] = ExtensionSlots(
    "sign_in_methods"
)
_SIGN_IN_METHOD_DEFAULTS: Dict[str, Any] = {
    "password": False,
    "passkey": False,
    "oauth": [],
    "saml": [],
}


def register_reauthentication_source(name: str, source: ReauthenticationSource) -> None:
    """Add a source of step-up's sign_in_methods, answering key ``name``.

    ``source(user_id, model_registry)`` answers a bool, or a list of
    ``{"id", "name"}``, about the requester's own account. A source of the
    same name is replaced (a module reload)."""
    _reauthentication_sources.register(name, source)


def sign_in_methods(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """The ways ``user_id`` can prove themselves again, for step-up's
    refusal: every key always present, false or empty where no loaded
    extension answers. Only ever asked about the requester's own account.
    A source that fails is logged and answers its default."""
    methods = {
        name: (list(value) if isinstance(value, list) else value)
        for name, value in _SIGN_IN_METHOD_DEFAULTS.items()
    }
    for name, answer in _reauthentication_sources.each(user_id, model_registry):
        methods[name] = answer
    return methods


_mfa_sources: Dict[str, MFAMethodSource] = {}


def register_mfa_source(name: str, source: MFAMethodSource) -> None:
    """Add (or, on a module reload, replace) the source called ``name``."""
    _mfa_sources[name] = source


def mfa_login_methods(user_id: str, model_registry: Any) -> List[Dict[str, str]]:
    """Every source's methods for ``user_id``: a user with any of them is
    challenged for a second factor."""
    return [
        method
        for source in list(_mfa_sources.values())
        for method in source.login_methods(user_id, model_registry)
    ]


def verify_mfa_login_code(user_id: str, code: str, model_registry: Any) -> bool:
    """Whether ``code`` is a current code of any source's for ``user_id``."""
    return any(
        source.verify_login_code(user_id, code, model_registry)
        for source in list(_mfa_sources.values())
        if source.verify_login_code is not None
    )


LoginCheck = Callable[[str, Any], None]

# Checks a sign-in passes before its session is issued, by the extension
# that owns each, registered when that extension's BLL module is imported
# (payment: an inactive subscription). ``check(user_id, model_registry)``
# refuses by raising an HTTPException. The table is process-global, so a
# check runs only for an app that loaded its extension.
_login_checks: Dict[str, LoginCheck] = {}


def register_login_check(extension_name: str, check: LoginCheck) -> None:
    """Add (or, on a module reload, replace) ``extension_name``'s login
    check."""
    _login_checks[extension_name] = check


def run_login_checks(user_id: str, model_registry: Any) -> None:
    """Run the login check of every extension loaded into
    ``model_registry``'s app for ``user_id``; the first to refuse raises.
    ``UserManager._complete_login`` calls this for password, MFA and every
    sign-in extension's login alike."""
    loaded = model_registry.loaded_extension_names()
    for extension_name, check in list(_login_checks.items()):
        if extension_name in loaded:
            check(user_id, model_registry)


# Observers of what happens to accounts outside any manager method, by the
# extension that owns each, registered when its BLL module is imported
# (meta_logging: the audit log). ``observer(event, user_id, ip_address,
# model_registry)``; the events are ``login``, ``login_failed`` and
# ``register``. The table is process-global: an observer checks that the
# app loaded its extension.
AuthObserver = Callable[[str, Optional[str], Optional[str], Any], None]
_auth_observers: ExtensionSlots[[str, Optional[str], Optional[str], Any], None] = (
    ExtensionSlots("auth_observer")
)


def register_auth_observer(extension_name: str, observer: AuthObserver) -> None:
    """Add (or, on a module reload, replace) ``extension_name``'s observer."""
    _auth_observers.register(extension_name, observer)


def notify_auth_event(
    event: str,
    user_id: Optional[str],
    model_registry: Any,
    ip_address: Optional[str] = None,
) -> None:
    """Tell every observer of ``event``. One that fails is logged and changes
    nothing: neither a sign-in nor its refusal waits on being observed."""
    for _ in _auth_observers.each(event, user_id, ip_address, model_registry):
        pass


# What a loaded extension adds to the answer of a registration, by the key it
# answers under (auth_mfa: ``mfa``, what an authenticator app needs).
# ``extra(user_id, model_registry)`` answers None to add nothing, as it does
# for an app that did not load its extension.
RegistrationExtra = Callable[[str, Any], Optional[Dict[str, Any]]]
_registration_extras: ExtensionSlots[[str, Any], Optional[Dict[str, Any]]] = (
    ExtensionSlots("registration_extra")
)


def register_registration_extra(key: str, extra: RegistrationExtra) -> None:
    """Add (or, on a module reload, replace) the source of ``key``."""
    _registration_extras.register(key, extra)


def registration_extras(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """Every loaded extension's addition to ``user_id``'s registration
    answer. One that fails is logged and left out: the account exists."""
    return {
        key: extra
        for key, extra in _registration_extras.each(user_id, model_registry)
        if extra is not None
    }


INTERNAL_ACCOUNT_REFUSED = "Internal accounts do not sign in"


def refuse_internal_account(user_id: Any) -> None:
    """403 for ROOT, SYSTEM and the template user. They hold every
    privilege and are seeded with predictable emails (``root@<domain>``);
    they act through API keys and server code, never a session. Every
    session issued and every external identity linked or matched by email
    passes through this, so no identity provider, proxy or directory that
    asserts one of their emails, or a link made to one, signs in as it."""
    if is_any_internal_id(str(user_id)):
        raise HTTPException(status_code=403, detail=INTERNAL_ACCOUNT_REFUSED)


def reset_session_hooks() -> None:
    """Test helper — clear every registered ``_session_hooks`` entry.

    Production code should never call this; it exists so test fixtures
    that load and unload the extension can drop stale state between
    tests without leaking hooks across module reloads.
    """
    for name in list(_session_hooks.keys()):
        _session_hooks[name] = None


# Metadata extension hooks — populated when `metadata.BLL_Metadata` is imported
# (Scope #3).
# Core code that historically called MetadataModel/UserMetadataManager/
# TeamMetadataManager directly now goes through these hooks; when the
# extension is not loaded, calls degrade to no-ops or empty results.
_metadata_hooks: dict = {
    "list_preferences": None,  # (user_id, model_registry) -> Dict[str,str]
    "list_user_metadata": None,  # (user_id, model_registry) -> List[Any]
    "user_manager_factory": None,  # (requester_id, target_id, model_registry, **kw) -> manager
    "team_manager_factory": None,  # (requester_id, target_team_id, model_registry, **kw) -> manager
    "create_user_metadata": None,  # (user_id, key, value, model_registry, *, requester_id) -> None
    "update_user_metadata": None,  # (id, value, model_registry, *, requester_id) -> None
}


def register_metadata_hooks(
    *,
    list_preferences=None,
    list_user_metadata=None,
    user_manager_factory=None,
    team_manager_factory=None,
    create_user_metadata=None,
    update_user_metadata=None,
) -> None:
    """Called when `metadata.BLL_Metadata` is imported."""
    for name, fn in (
        ("list_preferences", list_preferences),
        ("list_user_metadata", list_user_metadata),
        ("user_manager_factory", user_manager_factory),
        ("team_manager_factory", team_manager_factory),
        ("create_user_metadata", create_user_metadata),
        ("update_user_metadata", update_user_metadata),
    ):
        if fn is not None:
            _metadata_hooks[name] = fn


# The auth_invitations (``_invitation_hooks``) and acl_rbac (``_acl_hooks``)
# hook registries — plus their ``register_*`` helpers — now live at the
# database layer in ``database/HookRegistries.py``, at/below their
# ``StaticPermissions`` consumer (issue #222). They are re-exported at the
# top of this module for backward compatibility; extensions still register
# into them, and this module still reads ``_invitation_hooks`` internally.


# The privacy (``_pii_hooks``) and federation (``_registry_hooks``) hook
# registries — plus their ``register_*`` helpers — now live at the lib layer in
# ``lib/Hooks.py``, at/below their lib/ consumers (issue #221; same inversion as
# issue #222). Re-exported here for backward compatibility with the privacy and
# federation extensions that register into them through BLL_Auth; the dict
# objects are shared by identity so registrations remain visible either way.
from zephyrex.lib.Hooks import (
    _pii_hooks as _pii_hooks,
    _registry_hooks as _registry_hooks,
    register_pii_hooks as register_pii_hooks,
    register_registry_hooks as register_registry_hooks,
)

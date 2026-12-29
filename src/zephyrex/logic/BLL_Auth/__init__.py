# SPDX-License-Identifier: AGPL-3.0-or-later
from zephyrex.logic.BLL_Auth._shared import (
    _BCRYPT_ROUNDS as _BCRYPT_ROUNDS,
    _acl_hooks as _acl_hooks,
    resolve_api_key_principal_slot as resolve_api_key_principal_slot,
    _invitation_hooks as _invitation_hooks,
    lockout_slots as lockout_slots,
    _metadata_hooks as _metadata_hooks,
    _pii_hooks as _pii_hooks,
    _registry_hooks as _registry_hooks,
    _session_hooks as _session_hooks,
    INTERNAL_ACCOUNT_REFUSED as INTERNAL_ACCOUNT_REFUSED,
    InvalidGrantError as InvalidGrantError,
    MFAMethodSource as MFAMethodSource,
    make_user_id_grant_validator as make_user_id_grant_validator,
    mfa_login_methods as mfa_login_methods,
    OneTimeTokenMixin as OneTimeTokenMixin,
    PasswordlessGrantRegistry as PasswordlessGrantRegistry,
    PendingSessionError as PendingSessionError,
    UserIdGrantPayload as UserIdGrantPayload,
    notify_auth_event as notify_auth_event,
    register_acl_hooks as register_acl_hooks,
    register_api_key_hooks as register_api_key_hooks,
    register_auth_observer as register_auth_observer,
    register_invitation_hooks as register_invitation_hooks,
    register_lockout_hooks as register_lockout_hooks,
    register_login_check as register_login_check,
    register_metadata_hooks as register_metadata_hooks,
    register_mfa_source as register_mfa_source,
    register_reauthentication_source as register_reauthentication_source,
    sign_in_methods as sign_in_methods,
    register_pii_hooks as register_pii_hooks,
    register_registry_hooks as register_registry_hooks,
    register_registration_extra as register_registration_extra,
    register_session_hooks as register_session_hooks,
    refuse_internal_account as refuse_internal_account,
    require_team_membership as require_team_membership,
    reset_session_hooks as reset_session_hooks,
    verify_mfa_login_code as verify_mfa_login_code,
)
from zephyrex.logic.BLL_Auth.user import (
    UserCredentialManager as UserCredentialManager,
    UserCredentialModel as UserCredentialModel,
    UserManager as UserManager,
    UserModel as UserModel,
    refuse_email_like_username as refuse_email_like_username,
)
from zephyrex.logic.BLL_Auth.account_deletion import (
    AccountDeletedHandler as AccountDeletedHandler,
    account_deleted as account_deleted,
    on_account_deleted as on_account_deleted,
)
from zephyrex.logic.BLL_Auth.team import (
    TeamManager as TeamManager,
    TeamModel as TeamModel,
)
from zephyrex.logic.BLL_Auth.role import (
    RoleManager as RoleManager,
    RoleModel as RoleModel,
)
from zephyrex.logic.BLL_Auth.user_team import (
    UserTeamManager as UserTeamManager,
    UserTeamModel as UserTeamModel,
)
from zephyrex.logic.BLL_Auth.rate_limit import (
    RateLimitPolicyManager as RateLimitPolicyManager,
    RateLimitPolicyModel as RateLimitPolicyModel,
)

# Symbols anchored in core. Classes extracted to extensions are imported
# from those extensions.
__all__ = [
    "UserModel",
    "UserManager",
    "UserCredentialModel",
    "UserCredentialManager",
    "TeamModel",
    "AccountDeletedHandler",
    "account_deleted",
    "on_account_deleted",
    "TeamManager",
    "RoleModel",
    "RoleManager",
    "UserTeamModel",
    "UserTeamManager",
    "RateLimitPolicyModel",
    "RateLimitPolicyManager",
]


from zephyrex.lib.AuthProvider import register_auth_provider

register_auth_provider(UserManager)

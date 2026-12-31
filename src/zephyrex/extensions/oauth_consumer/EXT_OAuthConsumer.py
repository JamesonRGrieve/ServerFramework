# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign in with another identity provider: OAuth 2.0 and OpenID Connect.

One sign-in engine for every provider. Google, Microsoft, GitHub, Amazon
and Forgejo are named providers; any other OpenID provider (Keycloak,
Auth0, Okta, Entra ID, Cognito…) is the ``oidc`` provider, configured by
its issuer. Each provider instance is one client registration; its client
secret is a write-only setting. The flow, the identities and the routes
live in ``BLL_OAuthConsumer``; the protocol in ``IdentityProvider``.

The complementary ``oauth_provider`` extension is the server side: other
applications signing in against this server.
"""

from typing import Any, ClassVar, Dict, List, Optional, Set

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    ability,
)
from zephyrex.extensions.oauth_consumer.ConnectedAccounts import may_use
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop, off_loop

SIGN_IN_INSTANCE_DEFAULT = "authentik"


def live_instances(model_registry: Any, provider_id: str, name: str) -> List[Any]:
    """The provider's instances named ``name`` that aren't deleted (a lookup
    as root sees deleted rows unless told not to)."""
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Providers import ProviderInstanceModel

    InstanceDB = ProviderInstanceModel.DB(model_registry.DB.manager.Base)
    rows = InstanceDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[
            InstanceDB.provider_id == provider_id,
            InstanceDB.name == name,
            InstanceDB.deleted_at.is_(None),
        ],
        return_type="dto",
        override_dto=ProviderInstanceModel,
    )
    return list(rows or [])


def sign_in_instance_name() -> Optional[str]:
    """The name of the operator's sign-in instance (``OIDC_CONSUMER_INSTANCE``,
    default ``authentik``) when ``OIDC_CONSUMER_ISSUER_URL`` is set, else None."""
    from zephyrex.lib.Environment import env

    if not (env("OIDC_CONSUMER_ISSUER_URL") or "").strip():
        return None
    return (env("OIDC_CONSUMER_INSTANCE") or "").strip() or SIGN_IN_INSTANCE_DEFAULT


def ensure_sign_in_instance(as_requester: Any) -> Optional[str]:
    """The root-scoped ``oidc`` instance the server signs people in with,
    made once when ``OIDC_CONSUMER_ISSUER_URL`` is set; its name, or None.

    The instance is named by ``OIDC_CONSUMER_INSTANCE`` (default
    ``authentik``): the client's button and the redirect URI
    ``<APP_URI>/user/close/<name>`` use the name. Its client id, secret and
    issuer stay in the environment (``OIDC_CONSUMER_*``, read by PRV_OIDC).
    A live instance already there by that name is left as it is."""
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Providers import ProviderInstanceManager, ProviderManager

    name = sign_in_instance_name()
    if name is None:
        return None
    root_id = env("ROOT_ID")
    provider = as_requester(ProviderManager, root_id).get(name="oidc")
    instances = as_requester(ProviderInstanceManager, root_id)
    live = live_instances(instances.model_registry, provider.id, name)
    if not live:
        instances.create(name=name, provider_id=provider.id, scope="root")
        logger.info("oauth_consumer: made the %s sign-in instance (oidc)", name)
    return name


class EXT_OAuthConsumer(AbstractStaticExtension):
    name: ClassVar[str] = "oauth_consumer"
    version: ClassVar[str] = "2.0.0"
    description: ClassVar[str] = (
        "Sign in with Google, Microsoft, GitHub, Amazon, Forgejo or any "
        "OpenID Connect provider (OAuth 2.0 with PKCE)"
    )

    _env: ClassVar[Dict[str, Any]] = {
        "OAUTH_CONSUMER_REDIRECT_URIS": "",
        "OIDC_CONSUMER_INSTANCE": SIGN_IN_INSTANCE_DEFAULT,
    }

    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="auth_session",
                friendly_name="Sessions",
                reason="A sign-in issues a persisted session",
            ),
            EXT_Dependency(
                name="auth_invitations",
                friendly_name="Invitations",
                optional=True,
                reason="REGISTRATION_MODE=invite admits a new user by invitation",
            ),
        ]
    )

    _abilities: ClassVar[Set[str]] = {
        "list_oauth_providers",
        "list_oauth_identities",
        "oauth_access_token",
    }

    @classmethod
    def on_initialize(cls) -> bool:
        """Provider tokens and PKCE verifiers are stored encrypted: without
        an encryption key the extension refuses to run."""
        from zephyrex.lib.SecretEncryption import (
            MissingFernetKeyError,
            assert_encryption_available,
        )

        try:
            assert_encryption_available()
        except MissingFernetKeyError as exc:
            logger.error("oauth_consumer refusing to initialize: %s", exc)
            return False
        from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import (
            OAUTH_IDENTITY_LINKS,
        )

        OAUTH_IDENTITY_LINKS.join_merges()
        return True

    @classmethod
    def on_start(cls) -> None:
        """The operator's sign-in instance, when its issuer is configured
        (``ensure_sign_in_instance``). With an issuer set and no ``oidc``
        provider in the database, the server refuses to start."""
        from fastapi import HTTPException

        from zephyrex import ExtensionLoadError

        try:
            ensure_sign_in_instance(cls.as_requester)
        except HTTPException as error:
            if error.status_code == 404:
                # An issuer is set, so this server signs people in through it
                # (often as the only way in): starting without it would leave
                # nobody able to sign in, with only a warning to show for it.
                raise ExtensionLoadError(
                    "oauth_consumer: OIDC_CONSUMER_ISSUER_URL is set but the "
                    "oidc provider is not in the database (seeding off: "
                    "SEED_DATA=false?), so no sign-in instance can be made"
                ) from error
            logger.warning("oauth_consumer: no sign-in instance: %s", error.detail)

    @classmethod
    def validate_config(cls) -> List[str]:
        from zephyrex.lib.SecretEncryption import (
            MissingFernetKeyError,
            assert_encryption_available,
        )

        try:
            assert_encryption_available()
        except MissingFernetKeyError as exc:
            return [str(exc)]
        return []

    @classmethod
    @ability("list_oauth_providers")
    @off_loop
    def list_oauth_providers(cls) -> List[Dict[str, Any]]:
        """The providers users can sign in with: the name to pass as
        ``provider``, the provider, its display name and kind."""
        from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import (
            OAuthConsumerManager,
        )
        from zephyrex.lib.Environment import env

        manager = cls.as_requester(OAuthConsumerManager, env("ROOT_ID"))
        listed = manager.providers_list()
        return [entry.model_dump() for entry in listed.providers]

    @classmethod
    @ability("list_oauth_identities")
    @off_loop
    def list_oauth_identities(cls, requester_id: str) -> List[Dict[str, Any]]:
        """The requester's identities at providers (no tokens)."""
        from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import (
            OAuthIdentityManager,
            OAuthIdentityView,
        )

        manager = cls.as_requester(OAuthIdentityManager, requester_id)
        return [
            OAuthIdentityView.of(identity).model_dump(mode="json")
            for identity in manager.list() or []
        ]

    @classmethod
    @ability("oauth_access_token")
    async def oauth_access_token(
        cls, requester_id: str, identity_id: str
    ) -> Dict[str, Any]:
        """A current access token at the provider for one of the
        requester's identities, refreshed when it lapsed."""
        from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import (
            OAuthIdentityManager,
            current_access_token,
        )

        manager = await call_off_loop(
            cls.as_requester, OAuthIdentityManager, requester_id
        )
        token = await current_access_token(manager, identity_id)
        return token.model_dump(mode="json")


async def delegated_access_token(
    user_id: str,
    identity_provider: str,
    required_scope: str,
    service: str,
    model_registry: Any,
) -> str:
    """A current access token at ``identity_provider`` (e.g. ``google``)
    for ``user_id``, from the most recently used of their linked identities
    there whose sign-in granted ``required_scope``: for extensions reaching a
    user's own data at a service (their Drive, their calendar). 409 when
    they never signed in with that provider; 403 when no sign-in granted
    the scope (sign in again to grant it). ``service`` names it in the
    message. Someone may have linked several accounts: the most recently
    used one that grants it is chosen, of those not paused and, in an agent's
    turn, connected to the agent (``ConnectedAccounts``); 409 when none is
    left."""
    from fastapi import HTTPException

    if "oauth_consumer" not in model_registry.loaded_extension_names():
        raise HTTPException(
            status_code=409, detail=f"{service} needs sign-in through oauth_consumer"
        )
    identities = [
        i
        for i in await EXT_OAuthConsumer.list_oauth_identities(user_id)
        if i["provider"] == identity_provider
    ]
    if not identities:
        raise HTTPException(
            status_code=409,
            detail=f"Sign in with {identity_provider} to reach your {service}",
        )
    usable = [
        i for i in identities if not i["paused"] and may_use(identity_provider, i["id"])
    ]
    if not usable:
        raise HTTPException(
            status_code=409,
            detail=f"The account to use for {service} is paused or no longer linked",
        )
    usable.sort(key=lambda i: i.get("last_login_at") or "", reverse=True)
    for identity in usable:
        token = await EXT_OAuthConsumer.oauth_access_token(user_id, identity["id"])
        if required_scope in (token.get("scopes") or "").split():
            return str(token["access_token"])
    raise HTTPException(
        status_code=403,
        detail=f"Your sign-in does not allow reading your {service}; sign in again to allow it",
    )

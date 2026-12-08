# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign-in with Kerberos: HTTP Negotiate (RFC 4559) over SPNEGO or bare
Kerberos GSSAPI tokens, for desktop single sign-on against Active Directory
or MIT realms.

``GET /v1/auth/kerberos/login/negotiate`` without credentials answers 401
``WWW-Authenticate: Negotiate``; the browser (or ``curl --negotiate``)
retries with ``Authorization: Negotiate <token>``. The token is accepted
by the first configured service keytab whose key opens it (see
``PRV_KerberosKeytab``); only instances an operator created (ROOT or
SYSTEM, owned by no user or team) are trusted, since whoever controls a
keytab controls whose tickets are believed. A success answers with the
mutual-authentication token in ``WWW-Authenticate`` and the same session
password login issues: the token in the body and the session cookies.

The client principal, realm-qualified, must be in the instance's allowed
realms. It maps to a local user through a :class:`KerberosPrincipalModel`
link, keyed by the principal. An unknown principal gets a new account
as ``REGISTRATION_MODE`` allows (``open`` and ``sso``; a principal
vouches for no email, so ``invite`` cannot admit it); a user's
links are made only by a proven sign-in or by ROOT/SYSTEM, never claimed
by a user, which would let them take over another's principal.
"""

import asyncio
import base64
import binascii
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Response, status
from pydantic import Field

from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    PermanentExternalError,
)
from zephyrex.extensions.kerberos_consumer.PRV_KerberosKeytab import (
    AcceptedPrincipal,
    Acceptor,
    PRV_KerberosKeytab,
    principal_realm,
)
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import DEFAULT_AUTH_RATE_LIMIT, rate_limit
from zephyrex.extensions.IdentityLink import (
    ExternalIdentityLinkManager,
    SignInResponse,
    register_external_account,
    register_identity_link,
    sign_in_answer,
    sign_in_user,
)
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.AbstractLogicManager import (
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.BLL_Providers import ProviderInstanceModel, ProviderManager
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.registry import BaseModel

NEGOTIATE = "Negotiate"
NEGOTIATE_CHALLENGE = {"WWW-Authenticate": NEGOTIATE}
KERBEROS_TAGS = ("Kerberos Sign-in",)


def negotiate_token(authorization: Optional[str]) -> Optional[bytes]:
    """The GSSAPI token of an ``Authorization: Negotiate <base64>`` header;
    None when the header is absent or another scheme. A Negotiate header
    whose token is not base64 is the client's error (400)."""
    scheme, _, credentials = (authorization or "").strip().partition(" ")
    if scheme.lower() != NEGOTIATE.lower() or not credentials.strip():
        return None
    try:
        return base64.b64decode(credentials.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The Negotiate token is not base64",
        ) from None


def unauthorized(detail: str) -> HTTPException:
    """401 with the Negotiate challenge, so the client can (re)try."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers=NEGOTIATE_CHALLENGE,
    )


class KerberosPrincipalModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    """A Kerberos principal that signs in as a local user."""

    principal: str = Field(
        ..., description="Realm-qualified Kerberos principal (alice@EXAMPLE.COM)"
    )
    realm: str = Field(..., description="The principal's realm")
    last_login_at: Optional[datetime] = Field(
        None, description="When the principal last signed in"
    )

    table_comment: ClassVar[str] = "Kerberos principals linked to local users"

    class Create(BaseModel, UserModel.Reference.ID):
        principal: str
        realm: Optional[str] = Field(
            None, description="Computed from the principal; any value sent is replaced"
        )

    class Update(BaseModel):
        last_login_at: Optional[datetime] = Field(
            None, description="Set by sign-in only"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        principal: Optional[StringSearchModel] = None
        realm: Optional[StringSearchModel] = None
        last_login_at: Optional[DateSearchModel] = None


class KerberosLoginResponse(SignInResponse):
    """The session password login issues for the signed-in principal's
    user, or its MFA challenge (see ``SignInResponse``)."""

    principal: str
    user_id: str


class KerberosPrincipalManager(ExternalIdentityLinkManager, RouterMixin):
    """A user's linked principals (read and unlink), and Negotiate sign-in.
    The link rules are ``ExternalIdentityLinkManager``'s; a link also
    records the principal's realm."""

    _model = KerberosPrincipalModel
    prefix: ClassVar[Optional[str]] = "/v1/auth/kerberos"
    tags: ClassVar[Optional[List[str]]] = list(KERBEROS_TAGS)
    identity_columns: ClassVar[Tuple[str, ...]] = ("principal",)
    linked_by_signing_in: ClassVar[str] = (
        "Kerberos principals are linked by signing in with them"
    )
    not_edited: ClassVar[str] = "Kerberos principal links are not edited"
    names_required: ClassVar[str] = "A link names its principal and its user"
    already_linked: ClassVar[str] = "That principal is already linked"

    def checked_identity(self, key: Dict[str, str]) -> Dict[str, Any]:
        try:
            realm = principal_realm(key["principal"])
        except InvalidInputExternalError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return {**key, "realm": realm}

    def trusted_acceptors(self) -> List[Tuple[str, Acceptor]]:
        """The configured keytab instances an operator owns, in creation
        order. An instance a user or team created is never trusted: its
        keytab would let them vouch for any principal."""
        root_id = env("ROOT_ID")
        provider = ProviderManager(
            model_registry=self.model_registry, requester_id=root_id
        ).get(name=PRV_KerberosKeytab.name)
        # ROOT's reads include deleted rows; a deleted instance is gone.
        InstanceDB = ProviderInstanceModel.DB(self.model_registry.DB.manager.Base)
        instances: List[ProviderInstanceModel] = InstanceDB.list(
            requester_id=root_id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=ProviderInstanceModel,
            filters=[
                InstanceDB.provider_id == provider.id,
                InstanceDB.deleted_at.is_(None),
            ],
        )
        acceptors: List[Tuple[str, Acceptor]] = []
        for instance in sorted(instances or [], key=lambda i: i.created_at):
            if not (
                instance.enabled is not False
                and instance.user_id is None
                and instance.team_id is None
                and server_side(str(instance.created_by_user_id))
                and PRV_KerberosKeytab.is_configured_instance(instance)
            ):
                continue
            try:
                acceptors.append((instance.name, PRV_KerberosKeytab.acceptor(instance)))
            except PermanentExternalError as exc:
                logger.error("kerberos_consumer: instance %s: %s", instance.name, exc)
        return acceptors

    async def accept(self, token: bytes) -> Tuple[AcceptedPrincipal, Acceptor]:
        """The principal ``token`` proves, by the first trusted keytab that
        opens it. 503 when no keytab is configured; 401 when none accepts."""
        acceptors = await call_off_loop(self.trusted_acceptors)
        if not acceptors:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Kerberos sign-in is not configured",
            )
        for instance_name, acceptor in acceptors:
            try:
                accepted = await asyncio.to_thread(acceptor.accept, token)
            except InvalidInputExternalError as exc:
                logger.info(
                    "kerberos_consumer: %s refused a token: %s", instance_name, exc
                )
                continue
            except PermanentExternalError as exc:
                logger.error("kerberos_consumer: %s: %s", instance_name, exc)
                continue
            return accepted, acceptor
        raise unauthorized("Kerberos authentication failed")

    def _sign_in(
        self, accepted: AcceptedPrincipal, response: Response
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        user = self.resolve_user(accepted)
        return user, sign_in_answer(user, self.model_registry, response)

    def resolve_user(self, accepted: AcceptedPrincipal) -> Dict[str, Any]:
        """The local user ``accepted`` signs in as, created on first sign-in
        when registration is open."""
        link = self.linked(principal=accepted.principal)
        if link is None:
            user_id = register_external_account(
                self.model_registry,
                source="kerberos_consumer",
                identity=accepted.principal,
                refusal="No account is linked to this Kerberos principal",
            )
            link = self._link(
                user_id, principal=accepted.principal, realm=accepted.realm
            )
        sign_in_user(
            self.model_registry,
            link.user_id,
            status.HTTP_403_FORBIDDEN,
            "The account is disabled",
        )
        found = self._user(str(link.user_id))
        self.stamp(link)
        return found

    @custom_route(
        method="GET",
        path="/login/negotiate",
        output_model=KerberosLoginResponse,
        authentication_type="none",
        openapi_tags=KERBEROS_TAGS,
        expose_in=(ExposeIn.REST,),
        summary="Sign in with Kerberos (HTTP Negotiate, RFC 4559)",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    async def negotiate_route(
        self, request: Request, response: Response
    ) -> KerberosLoginResponse:
        token = negotiate_token(request.headers.get("authorization"))
        if token is None:
            raise unauthorized("Kerberos sign-in: send Authorization: Negotiate")
        accepted, acceptor = await self.accept(token)
        if accepted.realm not in acceptor.allowed_realms:
            logger.info(
                "kerberos_consumer: realm %s is not allowed (%s)",
                accepted.realm,
                accepted.principal,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Sign-in from this Kerberos realm is not allowed",
            )
        user, answer = await call_off_loop(self._sign_in, accepted, response)
        if accepted.reply_token:
            response.headers["WWW-Authenticate"] = (
                f"{NEGOTIATE} {base64.b64encode(accepted.reply_token).decode()}"
            )
        return KerberosLoginResponse(
            principal=accepted.principal, user_id=str(user["id"]), **answer
        )


# A deleted account's Kerberos principals are deleted with it; a merge moves them to the
# surviving account (one it already holds is dropped).
register_identity_link("kerberos_consumer", KerberosPrincipalModel, key=("principal",))

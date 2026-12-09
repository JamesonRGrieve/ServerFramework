# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign-in from the identity a trusted reverse proxy asserts.

``POST /v1/auth/proxy/login`` signs in the user an authenticating reverse
proxy (oauth2-proxy, Authelia, Authentik's outpost, Apache ``mod_auth_*``,
nginx ``auth_request``) has already authenticated, and names in a request
header.

Trust. The headers are believed only when the connection's peer is in
``PROXY_AUTH_CONSUMER_TRUSTED_PROXIES``; from anyone else they are ignored,
since any client can send them. An empty list believes no one, and a
malformed one (or a wildcard) is a misconfiguration that believes no one
(503). The proxy must set or strip each header on every request: a header
sent more than once is refused (400), since a proxy that appends rather than
replaces would put the client's own value first.

Mapping.

- ``PROXY_AUTH_CONSUMER_USER_HEADER`` (default ``X-Forwarded-User``; e.g.
  ``X-Remote-User`` or ``Remote-User``) carries the identity: the proxy's
  stable name for the user, matched exactly (case-sensitive). It may not be
  empty, longer than :data:`MAX_IDENTITY_LENGTH`, or hold control
  characters or a comma (the shape of two values joined).
- ``PROXY_AUTH_CONSUMER_NAME_HEADER`` (default ``X-Forwarded-Name``) gives
  a new account its display name.
- ``PROXY_AUTH_CONSUMER_EMAIL_HEADER`` (default ``X-Forwarded-Email``) is
  read only when ``PROXY_AUTH_CONSUMER_TRUST_EMAIL`` says the proxy vouches
  for the emails it asserts (it verified them). Then an identity with no
  link may sign in to the one account that has that email, and a new
  account gets it. Otherwise the email is ignored entirely: a new account
  has none, so an asserted email can neither reach nor shadow an existing
  account.
- Groups are not consumed: mapping them to teams or roles would let the
  proxy grant permissions, which is not this extension's to decide.

A user is found by a :class:`UserProxyAuthLinkModel` keyed by the identity.
With no link (and no trusted email match) a new account is made as
``REGISTRATION_MODE`` allows (``invite`` needs a pending invitation for a
trusted email). Links are made only by a sign-in through the trusted proxy
or by ROOT/SYSTEM, never claimed by a user; nothing links to, or signs in
as, ROOT, SYSTEM or the template user. A success issues the session
password login issues (or its MFA challenge).

The route is rate limited per client address; behind a proxy that address
is the proxy's unless ``TRUSTED_PROXIES`` also names it, so that
``X-Forwarded-For`` gives each user their own allowance.
"""

import re
import unicodedata
from datetime import datetime
from typing import Any, ClassVar, Dict, List, NamedTuple, Optional, Tuple

from fastapi import HTTPException, Request, Response, status
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env, env_bool
from zephyrex.logic.BLL_Auth.email_verified import mark_email_verified
from zephyrex.lib.InboundSecurity import (
    DEFAULT_AUTH_RATE_LIMIT,
    RepeatedHeader,
    peer_is_trusted,
    rate_limit,
    single_header,
)
from zephyrex.extensions.IdentityLink import (
    ExternalIdentityLinkManager,
    SignInResponse,
    register_identity_link,
    sign_in_answer,
    sign_in_user,
)
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractLogicManager import (
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import UserManager, UserModel
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.registry import BaseModel

ROUTE_PREFIX = "/v1/auth/proxy"
PROXY_AUTH_TAGS = ("Proxy Header Sign-in",)
DEFAULT_USER_HEADER = "X-Forwarded-User"
DEFAULT_EMAIL_HEADER = "X-Forwarded-Email"
DEFAULT_NAME_HEADER = "X-Forwarded-Name"
MAX_IDENTITY_LENGTH = 256
MAX_EMAIL_LENGTH = 320
MAX_NAME_LENGTH = 256
# An RFC 7230 token restricted to letters, digits and hyphens: CGI-style
# servers fold ``X_Forwarded_User`` and ``X-Forwarded-User`` into one name,
# so a proxy stripping only one spelling would let a client's through.
_HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")
_EMAIL = re.compile(r"[^@\s,]+@[^@\s,]+")


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _misconfigured() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Proxy sign-in is misconfigured",
    )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class UserProxyAuthLinkModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    """An identity the trusted proxy asserts, which signs in as a user."""

    identity: str = Field(..., description="The identity the proxy asserts, exactly")
    last_login_at: Optional[datetime] = Field(
        None,
        description="Last successful proxy sign-in",
        json_schema_extra={"bookkeeping": True},
    )

    table_comment: ClassVar[str] = "Links a local user to a proxy-asserted identity"

    class Create(BaseModel, UserModel.Reference.ID):
        identity: str

    class Update(BaseModel):
        last_login_at: Optional[datetime] = Field(
            None, description="Set by sign-in only"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        identity: Optional[StringSearchModel] = None
        last_login_at: Optional[DateSearchModel] = None


class ProxyLoginRequest(RouteModel):
    """Nothing: the credential is the trusted proxy's headers."""


class ProxyLoginResponse(SignInResponse):
    """The session password login issues for the asserted user, or its MFA
    challenge (see ``SignInResponse``)."""

    identity: str
    user_id: str


# ---------------------------------------------------------------------------
# The asserted identity
# ---------------------------------------------------------------------------


class AssertedIdentity(NamedTuple):
    """What the trusted proxy says about the user."""

    identity: str
    email: Optional[str]
    name: Optional[str]


def _header_name(key: str, default: str) -> str:
    """The configured header name; 503 when it is not a plain token."""
    name = (env(key) or default).strip()
    if not _HEADER_NAME.fullmatch(name):
        logger.error("proxy_auth_consumer: %s is not a header name", key)
        raise _misconfigured()
    return name


def _from_trusted_proxy(request: Request) -> bool:
    """The connection's peer is a configured authenticating proxy. A
    malformed allow-list is a misconfiguration that trusts no one (503)."""
    try:
        return peer_is_trusted(
            request.client.host if request.client else None,
            env("PROXY_AUTH_CONSUMER_TRUSTED_PROXIES") or "",
        )
    except ValueError as exc:
        logger.error(
            "proxy_auth_consumer: PROXY_AUTH_CONSUMER_TRUSTED_PROXIES: %s", exc
        )
        raise _misconfigured() from None


def _single_value(request: Request, header: str, limit: int) -> Optional[str]:
    """The header's one value, as UTF-8, stripped; None when absent or
    blank. 400 when it is sent twice, is not UTF-8, is longer than
    ``limit`` or holds a control character."""
    try:
        raw = single_header(request.headers, header)
    except RepeatedHeader as exc:
        raise _bad_request(str(exc)) from None
    if raw is None:
        return None
    try:
        value = raw.encode("latin-1").decode("utf-8").strip()
    except UnicodeError:
        raise _bad_request(f"{header} is not UTF-8") from None
    if len(value) > limit:
        raise _bad_request(f"{header} is too long")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise _bad_request(f"{header} holds a control character")
    return value or None


def asserted_identity(request: Request) -> AssertedIdentity:
    """The identity the trusted proxy asserts for this request. 401 when
    the peer is not a trusted proxy or asserts no one; 400 when a header
    is malformed."""
    user_header = _header_name("PROXY_AUTH_CONSUMER_USER_HEADER", DEFAULT_USER_HEADER)
    name_header = _header_name("PROXY_AUTH_CONSUMER_NAME_HEADER", DEFAULT_NAME_HEADER)
    email_header = _header_name(
        "PROXY_AUTH_CONSUMER_EMAIL_HEADER", DEFAULT_EMAIL_HEADER
    )
    if not _from_trusted_proxy(request):
        if user_header in request.headers:
            logger.warning(
                "proxy_auth_consumer: ignored %s from %s, not a trusted proxy",
                user_header,
                request.client.host if request.client else "an unknown peer",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Proxy sign-in is accepted only through a trusted proxy",
        )
    identity = _single_value(request, user_header, MAX_IDENTITY_LENGTH)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The proxy asserted no user",
        )
    validate_identity(identity)
    email: Optional[str] = None
    if env_bool("PROXY_AUTH_CONSUMER_TRUST_EMAIL"):
        email = _single_value(request, email_header, MAX_EMAIL_LENGTH)
        if email is not None and not _EMAIL.fullmatch(email):
            raise _bad_request(f"{email_header} is not an email address")
        if email is not None:
            # Stored emails are normalized at registration; match the same.
            email = UserManager._normalize_identifier(email)
    name = _single_value(request, name_header, MAX_NAME_LENGTH)
    return AssertedIdentity(identity=identity, email=email, name=name)


def validate_identity(identity: str) -> None:
    """400 for an identity no proxy should assert: empty, too long, with a
    control character, or with a comma (two values joined into one)."""
    if not identity or len(identity) > MAX_IDENTITY_LENGTH:
        raise _bad_request("The asserted identity is empty or too long")
    if "," in identity or any(unicodedata.category(c) == "Cc" for c in identity):
        raise _bad_request("The asserted identity is not a single identity")


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class UserProxyAuthLinkManager(ExternalIdentityLinkManager, RouterMixin):
    """A user's proxy identities (read and unlink), and the sign-in. The
    link rules are ``ExternalIdentityLinkManager``'s."""

    _model = UserProxyAuthLinkModel
    prefix: ClassVar[Optional[str]] = ROUTE_PREFIX
    tags: ClassVar[Optional[List[str]]] = list(PROXY_AUTH_TAGS)
    identity_columns: ClassVar[Tuple[str, ...]] = ("identity",)
    linked_by_signing_in: ClassVar[str] = (
        "Proxy identities are linked by signing in with them"
    )
    not_edited: ClassVar[str] = "Proxy identity links are not edited"

    def checked_identity(self, key: Dict[str, str]) -> Dict[str, Any]:
        validate_identity(key["identity"])
        return key

    # -- signing in ---------------------------------------------------------

    def resolve_user(self, asserted: AssertedIdentity) -> Dict[str, Any]:
        """The active local user the asserted identity signs in as, linked
        (or created) on first sign-in."""
        link = self.linked(identity=asserted.identity) or self.first_link(
            {"identity": asserted.identity},
            method="proxy_auth",
            source="proxy_auth_consumer",
            identity=asserted.identity,
            email=asserted.email,
            display_name=asserted.name,
        )
        user = sign_in_user(
            self.model_registry,
            link.user_id,
            status.HTTP_403_FORBIDDEN,
            "The account is disabled",
        )
        # The email is asserted only when the proxy is trusted for it: a proof.
        if asserted.email:
            mark_email_verified(str(link.user_id), asserted.email, self.model_registry)
        self.stamp(link)
        return self._user(str(user.id))

    @custom_route(
        method="POST",
        path="/login",
        input_model=ProxyLoginRequest,
        output_model=ProxyLoginResponse,
        authentication_type="none",
        openapi_tags=PROXY_AUTH_TAGS,
        expose_in=(ExposeIn.REST,),
        summary="Sign in as the user the trusted proxy asserts",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def login_route(
        self, body: ProxyLoginRequest, request: Request, response: Response
    ) -> ProxyLoginResponse:
        asserted = asserted_identity(request)
        user = self.resolve_user(asserted)
        answer = sign_in_answer(user, self.model_registry, response)
        return ProxyLoginResponse(
            identity=asserted.identity, user_id=str(user["id"]), **answer
        )


# A deleted account's proxy-asserted identities are deleted with it; a merge moves them to the
# surviving account (one it already holds is dropped).
register_identity_link("proxy_auth_consumer", UserProxyAuthLinkModel, key=("identity",))

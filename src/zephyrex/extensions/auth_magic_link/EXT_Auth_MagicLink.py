# SPDX-License-Identifier: AGPL-3.0-or-later
"""Magic-link authentication extension manifest (Item 58)."""

from typing import Any, ClassVar, Dict, List, Optional, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.Logging import logger


class EXT_Auth_MagicLink(AbstractStaticExtension):
    """Passwordless email-link sign-in extension.

    Issues a one-time, hashed-at-rest token, emails it through ``EXT_Email``
    as a deep link, and exchanges the redeemed token for a normal session
    via ``UserManager.login_via_grant("magic_link", ...)``.
    """

    name: ClassVar[str] = "auth_magic_link"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Passwordless email magic-link authentication (Item 58)"
    )

    _env: ClassVar[Dict[str, Any]] = {
        "MAGIC_LINK_TTL_MINUTES": "15",
        "MAGIC_LINK_BASE_URL": "",
        "LINK_TOKEN_IN_FRAGMENT": "false",
    }

    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="email",
                friendly_name="Email",
                optional=False,
                # Required, so an app lists only auth_magic_link: email comes
                # with it, and stays out with it when it declines (sso).
                reason="Delivers the links; without it none reach their users",
            )
        ]
    )

    _abilities: ClassVar[Set[str]] = {"magic_link_request", "magic_link_verify"}
    _providers: ClassVar[List] = []

    @classmethod
    def declined_reason(cls) -> Optional[str]:
        """Under ``REGISTRATION_MODE=sso`` everyone signs in through single
        sign-on: an emailed link is a sign-in path the app does not offer,
        so its routes stay unmounted."""
        from zephyrex.lib.Environment import settings

        if settings.REGISTRATION_MODE == "sso":
            return "REGISTRATION_MODE=sso signs everyone in through single sign-on"
        return None

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing magic-link extension")
        return True

    @classmethod
    def validate_config(cls) -> List[str]:
        from zephyrex.lib.Environment import env as _env

        issues: List[str] = []
        if not _env("MAGIC_LINK_BASE_URL"):
            issues.append(
                "MAGIC_LINK_BASE_URL not configured; redirect target will be empty"
            )
        return issues

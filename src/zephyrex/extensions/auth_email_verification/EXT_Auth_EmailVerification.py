# SPDX-License-Identifier: AGPL-3.0-or-later
"""Email verify-link extension manifest (#94)."""

from typing import Any, ClassVar, Dict, List, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.Logging import logger


class EXT_Auth_EmailVerification(AbstractStaticExtension):
    """Proves a signed-in user's email with a verify link.

    Issues a one-time, hashed-at-rest token, emails it through ``EXT_Email``,
    and on redemption records the address as verified
    (``users.email_verified_at``) while the account still has it.
    """

    name: ClassVar[str] = "auth_email_verification"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Email verify links that prove a signed-in user's address (#94)"
    )

    _env: ClassVar[Dict[str, Any]] = {
        "EMAIL_VERIFICATION_TTL_MINUTES": "60",
        "EMAIL_VERIFICATION_MAX_PER_HOUR": "5",
        "EMAIL_VERIFICATION_BASE_URL": "",
        "LINK_TOKEN_IN_FRAGMENT": "false",
    }

    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="email",
                friendly_name="Email",
                optional=False,
                reason="Delivers the links; without it none reach their users",
            )
        ]
    )

    _abilities: ClassVar[Set[str]] = {"email_verification"}
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing email verification extension")
        return True

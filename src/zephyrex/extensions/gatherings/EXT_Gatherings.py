# SPDX-License-Identifier: AGPL-3.0-or-later
"""Events a host invites people to: who is coming, a waitlist when places
run out, and other times the guests propose (``BLL_Gatherings``)."""

from typing import Any, ClassVar, Dict, List, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.Logging import logger


class EXT_Gatherings(AbstractStaticExtension):
    name: ClassVar[str] = "gatherings"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Events a host invites people to, with their answers, a waitlist and proposed times"
    )

    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="calendar",
                friendly_name="Calendar",
                optional=True,
                reason="A gathering is put into its people's own calendars",
            ),
            EXT_Dependency(
                name="auth_notifications",
                friendly_name="Notifications",
                optional=True,
                reason="Guests are told of invitations, changes and free places",
            ),
        ]
    )
    _abilities: ClassVar[Set[str]] = set()
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        from zephyrex.extensions.gatherings import BLL_Gatherings  # noqa: F401

        logger.debug("gatherings initialized")
        return True

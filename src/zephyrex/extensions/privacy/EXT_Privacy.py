# SPDX-License-Identifier: AGPL-3.0-or-later
"""Privacy extension — PII classification, redaction, right-to-erasure."""

from typing import Any, ClassVar, Dict, List, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Logging import logger


class EXT_Privacy(AbstractStaticExtension):
    """PII classification, log redaction, GDPR right-to-erasure orchestration.

    Privacy/PII handling is a compliance concern, not a framework
    primitive. Deployments without PII obligations don't carry the
    classification metadata; this extension makes it opt-in.
    """

    name: ClassVar[str] = "privacy"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "PII classification metadata, redaction helpers, right-to-erasure "
        "and data-export orchestration for GDPR/CCPA compliance"
    )

    _env: ClassVar[Dict[str, Any]] = {
        # Days a deleted row is kept before the daily purge removes it for
        # good; unset, deletions stay soft for ever (see Purge).
        "PRIVACY_PURGE_DELETED_AFTER_DAYS": "",
        # immediate (the default) or off: whether deleting an account runs
        # the data erasers (see BLL_Retention).
        "PRIVACY_ERASURE": "",
        # Per eraser, days to keep its data or forever:
        # "payment=2555,agreements=forever".
        "PRIVACY_ERASURE_RETAIN": "",
    }
    _abilities: ClassVar[Set[str]] = {
        "pii_classify",
        "pii_redact",
        "right_to_erasure",
        "data_export",
        "privacy_legal_hold",
    }
    _providers: ClassVar[List] = []

    @classmethod
    def register_services(cls, model_registry: Any, requester_id: str) -> List[Any]:
        """The daily run of the erasures retention kept back, and the daily
        purge of what was deleted, when the app turned it on."""
        from zephyrex.extensions.privacy.Purge import purge_services

        return purge_services(model_registry, requester_id)

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing privacy extension")
        # Every extension's erasers are registered by now: settings naming one
        # that is not, or making no sense, stop the boot (ExtensionLoadError).
        from zephyrex.extensions.privacy.Erasure import (
            check_configuration,
            hook_account_deletion,
        )

        check_configuration()
        # Erasable data is the user's personal data: what an eraser erases, an
        # exporter exports (an app's own extension may have missed one).
        from zephyrex.extensions.privacy.Erasure import registered_erasers
        from zephyrex.extensions.privacy.Export import missing_exporters

        missing = missing_exporters(registered_erasers())
        if missing:
            logger.warning(
                "privacy: %s erase a user's data but export none of it "
                "(register_exporter)",
                ", ".join(sorted(missing)),
            )
        # Deleting an account erases what extensions hold about it.
        hook_account_deletion()
        return True

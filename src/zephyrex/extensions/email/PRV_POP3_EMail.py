# SPDX-License-Identifier: AGPL-3.0-or-later
"""POP3 + SMTP email provider — receive over POP3, send over SMTP.

Ported from the pre-zephyrex AGInfrastructure POP3 provider. POP3 has no
server-side search or folders, so this subclass of :class:`IMAPProvider`
overrides the receive side (``poplib``) and disables search; the SMTP send
path is inherited unchanged. Standard library only.
"""

from __future__ import annotations

import asyncio
import email as _email
import poplib
from typing import Any, ClassVar, Dict, List, Tuple

from zephyrex.extensions.AbstractExtensionProvider import (
    HealthReport,
    HealthStatus,
    InstanceSetting,
    ability,
)
from zephyrex.extensions.email.EXT_EMail import (
    AbstractEmailProvider,
    Capability,
)
from zephyrex.extensions.email.PRV_IMAP_EMail import (
    IMAPProvider,
    _decode_header_value,
    mailbox_settings,
)
from zephyrex.extensions.email.PinnedMail import GUARDED, pop3_class
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel


class POP3Provider(IMAPProvider):
    """Generic POP3 (receive) + SMTP (send) email provider."""

    name: ClassVar[str] = "pop3"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "POP3/SMTP email provider (receive + send)"

    _abilities: ClassVar = {"email_send", "email_get"}

    capabilities: ClassVar = frozenset(
        {Capability.SEND, Capability.LIST, Capability.READ}
    )

    receive_protocol: ClassVar[str] = "pop3"

    # A POP3 mailbox is not read over IMAP: none of IMAPProvider's inbound
    # poller settings apply.
    polls_imap: ClassVar[bool] = False
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *AbstractEmailProvider.instance_settings,
        *mailbox_settings("POP3", "pop3", port="995"),
    )

    @classmethod
    def services(cls) -> List[str]:
        return ["email", "pop3", "smtp", "messaging"]

    @classmethod
    def get_platform_name(cls) -> str:
        return "POP3"

    @classmethod
    def health_check(cls) -> HealthReport:
        cfg = cls._config(None)
        if not (cfg["imap_host"] and cfg["username"] and cfg["password"]):
            return HealthReport(
                HealthStatus.NOT_CONFIGURED,
                detail="POP3 host/username/password not configured",
            )
        try:
            conn: poplib.POP3
            if cfg["use_ssl"]:
                conn = poplib.POP3_SSL(cfg["imap_host"], cfg["imap_port"], timeout=5)
            else:
                conn = poplib.POP3(cfg["imap_host"], cfg["imap_port"], timeout=5)
            try:
                conn.quit()
            except Exception:
                pass
            return HealthReport(HealthStatus.OK, detail="POP3 reachable")
        except Exception as exc:  # noqa: BLE001 — defensive
            return HealthReport(
                HealthStatus.DOWN, detail=f"POP3 error: {type(exc).__name__}"
            )

    @classmethod
    @ability(name="email_get")
    async def get_emails(
        cls,
        provider_instance: ProviderInstanceModel,
        folder_name: str = "INBOX",
        max_emails: int = 10,
        page_size: int = 10,
    ) -> List[Dict[str, Any]]:
        """Fetch the most recent messages over POP3."""
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            return []
        return await asyncio.to_thread(cls._read_mailbox, bonded.sdk, max_emails)

    @classmethod
    def _read_mailbox(
        cls, cfg: Dict[str, Any], max_emails: int
    ) -> List[Dict[str, Any]]:
        """The newest ``max_emails`` messages, as summaries. Blocking: run it
        off the event loop."""
        conn: poplib.POP3
        try:
            pop3 = pop3_class(bool(cfg.get(GUARDED)), cfg["use_ssl"])
            conn = pop3(cfg["imap_host"], cfg["imap_port"])
            conn.user(cfg["username"])
            conn.pass_(cfg["password"])
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error connecting to POP3: {e}")
            return []
        try:
            count = len(conn.list()[1])  # query-lint: a mailbox, not a table
            start = max(1, count - max_emails + 1)
            out: List[Dict[str, Any]] = []
            for i in range(count, start - 1, -1):
                raw = b"\n".join(conn.retr(i)[1])
                msg = _email.message_from_bytes(raw)
                out.append(
                    {
                        "id": str(i),
                        "from": _decode_header_value(msg.get("From")),
                        "to": _decode_header_value(msg.get("To")),
                        "subject": _decode_header_value(msg.get("Subject")),
                        "date": _decode_header_value(msg.get("Date")),
                    }
                )
            return out
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error fetching POP3 emails: {e}")
            return []
        finally:
            try:
                conn.quit()
            except Exception:
                pass

    @classmethod
    @ability(name="email_search")
    async def search_emails(
        cls,
        provider_instance: ProviderInstanceModel,
        query: str,
        folder_name: str = "INBOX",
        max_emails: int = 10,
        date_range=None,
    ) -> List[Dict[str, Any]]:
        logger.warning("Server-side search is not supported by POP3")
        return []

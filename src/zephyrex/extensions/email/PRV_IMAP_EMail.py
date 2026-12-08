# SPDX-License-Identifier: AGPL-3.0-or-later
"""IMAP + SMTP email provider — receive over IMAP, send over SMTP.

Ported from the pre-zephyrex AGInfrastructure IMAP provider into the current
static ``AbstractEmailProvider`` format. Uses only the Python standard library
(``imaplib`` / ``smtplib`` / ``email``), so it has no optional driver guard.
"""

from __future__ import annotations

import asyncio
import email as _email
import imaplib
from decimal import Decimal
from email.header import decode_header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, ClassVar, Dict, List, Optional, Set, Tuple

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractProviderInstance_SDK,
    HealthReport,
    HealthStatus,
    InstanceSetting,
    ability,
)
from zephyrex.extensions.billing.BLL_CostModel import ConstantCostModel
from zephyrex.extensions.email.EXT_EMail import (
    AbstractEmailProvider,
    Attachment,
    Capability,
    FROM_EMAIL_SETTING,
    from_email_setting,
)
from zephyrex.extensions.email.InboundIMAP import IMAP_INBOUND_SETTINGS
from zephyrex.extensions.email.PinnedMail import GUARDED, imap_class, smtp_class
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    DegradationPolicy,
    TransientExternalError,
    fail_fast,
)
from zephyrex.extensions.RateLimit import RateLimit
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

SMTP_SUBMISSION_PORT = "587"


def mailbox_settings(
    env_prefix: str,
    protocol: str,
    *,
    port: str,
    host: Optional[str] = None,
    smtp_host: Optional[str] = None,
) -> Tuple[InstanceSetting, ...]:
    """The settings a mailbox is read (over ``protocol``, ``imap`` or
    ``pop3``) and sent from (over SMTP) with. The operator's instances
    default to the ``{env_prefix}_*`` environment variables."""
    server = protocol.upper()
    return (
        InstanceSetting(
            f"{protocol}_host",
            f"The {server} server",
            env=f"{env_prefix}_HOST",
            default=host,
        ),
        InstanceSetting(
            f"{protocol}_port",
            f"The {server} port",
            env=f"{env_prefix}_PORT",
            default=port,
        ),
        InstanceSetting(
            "smtp_host",
            "The SMTP submission server",
            env=f"{env_prefix}_SMTP_HOST",
            default=smtp_host,
        ),
        InstanceSetting(
            "smtp_port",
            "The SMTP submission port",
            env=f"{env_prefix}_SMTP_PORT",
            default=SMTP_SUBMISSION_PORT,
        ),
        InstanceSetting(
            "username", "The account's user name", env=f"{env_prefix}_USERNAME"
        ),
        InstanceSetting(
            "password",
            "The account's password (an app password where the service asks "
            "for one)",
            env=f"{env_prefix}_PASSWORD",
            secret=True,
            field="api_key",
        ),
        from_email_setting(f"{env_prefix}_FROM_EMAIL"),
        InstanceSetting(
            "use_ssl",
            f"Implicit TLS to the {server} server; false for a plain connection",
            env=f"{env_prefix}_USE_SSL",
            default="true",
        ),
    )


def _decode_header_value(value: Optional[str]) -> str:
    """Decode an RFC 2047 header into a plain string."""
    if not value:
        return ""
    parts = decode_header(value)
    out = ""
    for text, charset in parts:
        if isinstance(text, bytes):
            out += text.decode(charset or "utf-8", errors="replace")
        else:
            out += text
    return out


def imap_quoted(text: str) -> str:
    """``text`` as one IMAP quoted string (RFC 3501 §4.3): backslash and
    quote escaped. A line break or NUL cannot be quoted, so it is refused
    (ValueError) rather than sent, where it would end the command."""
    if any(c in text for c in "\r\n\x00"):
        raise ValueError("a line break or NUL cannot be in an IMAP string")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class IMAPProvider(AbstractEmailProvider):
    """Generic IMAP (receive) + SMTP (send) email provider."""

    name: ClassVar[str] = "imap"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "IMAP/SMTP email provider (receive + send)"

    _abilities: ClassVar[Set[str]] = {"email_send", "email_get", "email_search"}

    capabilities: ClassVar = frozenset(
        {
            Capability.SEND,
            Capability.LIST,
            Capability.SEARCH,
            Capability.READ,
            Capability.ATTACHMENTS,
        }
    )

    default_auth_strategy: ClassVar[str] = "basic"

    rate_limit: ClassVar[RateLimit] = RateLimit(rps=20, burst=40)
    degradation_policy: ClassVar[DegradationPolicy] = fail_fast()
    cost_model: ClassVar[ConstantCostModel] = ConstantCostModel(
        per_call_usd=Decimal("0.0")
    )

    dependencies: ClassVar[Dependencies] = Dependencies([])

    # The protocol the mailbox is read over: names its host and port settings.
    receive_protocol: ClassVar[str] = "imap"
    # Hosted mail services (Yahoo) name their servers; the inbound poller
    # defaults its host to ``default_imap_host``.
    default_imap_host: ClassVar[str] = ""
    default_smtp_host: ClassVar[str] = ""

    # An instance can also be a mailbox the inbound poller reads (see
    # InboundIMAP and SVC_InboundIMAP).
    polls_imap: ClassVar[bool] = True
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *AbstractEmailProvider.instance_settings,
        *mailbox_settings("IMAP", "imap", port="993"),
        *IMAP_INBOUND_SETTINGS,
    )

    @classmethod
    def services(cls) -> List[str]:
        return ["email", "imap", "smtp", "messaging"]

    @classmethod
    def get_platform_name(cls) -> str:
        return "IMAP"

    @classmethod
    def _config(cls, instance: Optional[ProviderInstanceModel]) -> Dict[str, Any]:
        """The instance's connection settings (the ``imap_*`` slots carry
        whichever protocol the mailbox is read over)."""
        protocol = cls.receive_protocol
        username = cls.setting(instance, "username")
        return {
            "imap_host": cls.setting(instance, f"{protocol}_host"),
            "imap_port": cls.setting_port(instance, f"{protocol}_port"),
            "smtp_host": cls.setting(instance, "smtp_host"),
            "smtp_port": cls.setting_port(instance, "smtp_port"),
            "username": username,
            "password": cls.setting(instance, "password"),
            "from_email": cls.setting(instance, FROM_EMAIL_SETTING) or username,
            "use_ssl": cls.setting_flag(instance, "use_ssl"),
            GUARDED: cls.guarded(instance),
        }

    @classmethod
    def validate_config(cls, instance: Optional[ProviderInstanceModel] = None) -> bool:
        cfg = cls._config(instance)
        if not cfg["imap_host"] or not cfg["username"] or not cfg["password"]:
            logger.error(f"{cls.get_platform_name()} host/username/password missing")
            return False
        return True

    @classmethod
    def health_check(cls) -> HealthReport:
        cfg = cls._config(None)
        if not cfg["imap_host"]:
            return HealthReport(HealthStatus.DOWN, detail="IMAP host not configured")
        try:
            conn: imaplib.IMAP4
            if cfg["use_ssl"]:
                conn = imaplib.IMAP4_SSL(cfg["imap_host"], cfg["imap_port"], timeout=5)
            else:
                conn = imaplib.IMAP4(cfg["imap_host"], cfg["imap_port"], timeout=5)
            try:
                conn.logout()
            except Exception:
                pass
            return HealthReport(HealthStatus.OK, detail="IMAP reachable")
        except Exception as exc:  # noqa: BLE001 — defensive
            return HealthReport(HealthStatus.DOWN, detail=f"IMAP error: {exc}")

    @classmethod
    def bond_instance(
        cls, instance: Optional[ProviderInstanceModel]
    ) -> Optional[AbstractProviderInstance_SDK]:
        cfg = cls._config(instance)
        if not cfg["imap_host"] or not cfg["username"] or not cfg["password"]:
            logger.error(f"{cls.get_platform_name()} connection parameters missing")
            return None
        try:
            cls.mail_server(instance, cfg["imap_host"], cfg["imap_port"])
            if cfg["smtp_host"]:
                cls.mail_server(instance, cfg["smtp_host"], cfg["smtp_port"])
        except ValueError as refused:
            logger.error(f"{cls.get_platform_name()} server refused: {refused}")
            return None
        return AbstractProviderInstance_SDK(cfg)

    @classmethod
    def _imap_connect(cls, cfg: Dict[str, Any]):
        imap = imap_class(bool(cfg.get(GUARDED)), cfg["use_ssl"])
        conn = imap(cfg["imap_host"], cfg["imap_port"])
        conn.login(cfg["username"], cfg["password"])
        return conn

    @classmethod
    @ability(name="email_send")
    async def send_email(
        cls,
        provider_instance: ProviderInstanceModel,
        recipient: str,
        subject: str,
        body: str,
        attachments: Optional[List[Attachment]] = None,
        importance: str = "normal",
    ) -> str:
        """Send an email over SMTP submission."""
        validation_error = cls._validate_send_inputs(
            recipient, subject, body, attachments
        )
        if validation_error:
            logger.error(validation_error)
            return validation_error

        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            raise TransientExternalError(
                f"Failed to send email: could not bond {cls.get_platform_name()}",
                provider=cls.name,
            )
        cfg = bonded.sdk
        from_email = cfg.get("from_email")
        if not from_email:
            raise TransientExternalError(
                "Failed to send email: from_email not configured", provider=cls.name
            )
        if not cfg.get("smtp_host"):
            raise TransientExternalError(
                "Failed to send email: SMTP host not configured", provider=cls.name
            )

        try:
            message = MIMEMultipart()
            message["From"] = from_email
            message["To"] = recipient
            message["Subject"] = subject
            subtype = "html" if "<html" in body.lower() else "plain"
            message.attach(MIMEText(body, subtype))
            if attachments:
                for attached in attachments:
                    part = MIMEApplication(attached.content)
                    part.add_header(
                        "Content-Disposition", "attachment", filename=attached.filename
                    )
                    message.attach(part)

            def deliver() -> None:
                # A blocking SMTP exchange (up to its 30 s timeout): on a
                # worker thread, not the event loop.
                smtp = smtp_class(bool(cfg.get(GUARDED)))
                with smtp(cfg["smtp_host"], cfg["smtp_port"], timeout=30) as server:
                    server.starttls()
                    server.login(cfg["username"], cfg["password"])
                    server.send_message(message)

            await asyncio.to_thread(deliver)
            return f"Email sent successfully to {recipient}"
        except BaseExternalError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error sending {cls.get_platform_name()} email: {e}")
            # The reason is logged; the answer names only the kind of
            # failure, never a server's or library's text.
            raise TransientExternalError(
                f"Failed to send email: {type(e).__name__}", provider=cls.name
            ) from e

    @classmethod
    def _read_messages(
        cls,
        cfg: Dict[str, Any],
        folder_name: str,
        text: Optional[str],
        max_emails: int,
    ) -> List[Dict[str, Any]]:
        """The newest ``max_emails`` messages of ``folder_name`` (those whose
        text holds ``text``, when given), as summaries. Blocking: run it off
        the event loop. The folder is one quoted IMAP string and the text a
        literal, so neither can add to the command."""
        try:
            mailbox = imap_quoted(folder_name)
        except ValueError as refused:
            logger.error(f"{cls.get_platform_name()} folder refused: {refused}")
            return []
        try:
            conn = cls._imap_connect(cfg)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error connecting to {cls.get_platform_name()} IMAP: {e}")
            return []
        try:
            conn.select(mailbox)
            if text is None:
                typ, data = conn.search(None, "ALL")
            else:
                conn.literal = text.encode("utf-8")
                typ, data = conn.search("UTF-8", "TEXT")
            if typ != "OK":
                return []
            ids = data[0].split()
            ids = ids[-max_emails:] if max_emails else ids
            out: List[Dict[str, Any]] = []
            for msg_id in reversed(ids):
                typ, msg_data = conn.fetch(msg_id, "(RFC822)")
                if typ != "OK" or not msg_data or not msg_data[0]:
                    continue
                msg = _email.message_from_bytes(msg_data[0][1])
                summary = {
                    "id": msg_id.decode(),
                    "from": _decode_header_value(msg.get("From")),
                    "to": _decode_header_value(msg.get("To")),
                    "subject": _decode_header_value(msg.get("Subject")),
                    "date": _decode_header_value(msg.get("Date")),
                }
                if text is not None:
                    del summary["to"]
                out.append(summary)
            return out
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error reading {cls.get_platform_name()} emails: {e}")
            return []
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    @classmethod
    def _read_messages(
        cls,
        cfg: Dict[str, Any],
        folder_name: str,
        text: Optional[str],
        max_emails: int,
    ) -> List[Dict[str, Any]]:
        """The newest ``max_emails`` messages of ``folder_name`` (those whose
        text holds ``text``, when given), as summaries. Blocking: run it off
        the event loop. The folder is one quoted IMAP string and the text a
        literal, so neither can add to the command."""
        try:
            mailbox = imap_quoted(folder_name)
        except ValueError as refused:
            logger.error(f"{cls.get_platform_name()} folder refused: {refused}")
            return []
        try:
            conn = cls._imap_connect(cfg)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error connecting to {cls.get_platform_name()} IMAP: {e}")
            return []
        try:
            conn.select(mailbox)
            if text is None:
                typ, data = conn.search(None, "ALL")
            else:
                conn.literal = text.encode("utf-8")
                typ, data = conn.search("UTF-8", "TEXT")
            if typ != "OK":
                return []
            ids = data[0].split()
            ids = ids[-max_emails:] if max_emails else ids
            out: List[Dict[str, Any]] = []
            for msg_id in reversed(ids):
                typ, msg_data = conn.fetch(msg_id, "(RFC822)")
                if typ != "OK" or not msg_data or not msg_data[0]:
                    continue
                msg = _email.message_from_bytes(msg_data[0][1])
                summary = {
                    "id": msg_id.decode(),
                    "from": _decode_header_value(msg.get("From")),
                    "to": _decode_header_value(msg.get("To")),
                    "subject": _decode_header_value(msg.get("Subject")),
                    "date": _decode_header_value(msg.get("Date")),
                }
                if text is not None:
                    del summary["to"]
                out.append(summary)
            return out
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error reading {cls.get_platform_name()} emails: {e}")
            return []
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    @classmethod
    @ability(name="email_get")
    async def get_emails(
        cls,
        provider_instance: ProviderInstanceModel,
        folder_name: str = "INBOX",
        max_emails: int = 10,
        page_size: int = 10,
    ) -> List[Dict[str, Any]]:
        """Fetch the most recent messages from a folder over IMAP."""
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            return []
        return await asyncio.to_thread(
            cls._read_messages, bonded.sdk, folder_name, None, max_emails
        )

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
        """Search a folder for messages whose text matches ``query``."""
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            return []
        return await asyncio.to_thread(
            cls._read_messages, bonded.sdk, folder_name, query, max_emails
        )

    @staticmethod
    @ability(name="email_draft")
    async def create_draft_email(
        provider_instance,
        recipient,
        subject,
        body,
        attachments=None,
        importance="normal",
    ):
        logger.warning("Creating drafts is not supported by the IMAP provider")
        return "Creating draft emails is not supported"

    @staticmethod
    @ability(name="email_reply")
    async def reply_to_email(provider_instance, message_id, body, attachments=None):
        logger.warning("Replying is not supported by the IMAP provider")
        return "Replying to emails is not supported"

    @staticmethod
    @ability(name="email_delete")
    async def delete_email(provider_instance, message_id):
        logger.warning("Deleting is not supported by the IMAP provider")
        return "Deleting emails is not supported"

    @staticmethod
    @ability(name="email_attachments")
    async def process_attachments(provider_instance, message_id):
        logger.warning("Processing attachments is not supported by the IMAP provider")
        return []

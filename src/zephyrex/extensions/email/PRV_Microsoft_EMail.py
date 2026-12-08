# SPDX-License-Identifier: AGPL-3.0-or-later
"""Microsoft (Outlook) email provider — Microsoft Graph API over OAuth token.

Ported from the pre-zephyrex AGInfrastructure Microsoft provider into the
current static ``AbstractEmailProvider`` format. Authenticates with a
pre-obtained OAuth2 access token against Microsoft Graph. Every call goes
through the provider's ``ProviderHTTPClient`` (:meth:`_send_http_client`),
so a user's ``api_url`` is held to the SSRF guard where it is connected to,
not only where it is configured.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, ClassVar, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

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
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    DegradationPolicy,
    TransientExternalError,
    fail_fast,
)
from zephyrex.extensions.RateLimit import RateLimit
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel


def search_phrase(query: str) -> str:
    """``query`` as one quoted Graph ``$search`` phrase: a quote or a
    backslash in it is escaped, so it cannot end the phrase early."""
    escaped = query.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class MicrosoftProvider(AbstractEmailProvider):
    """Microsoft Outlook email provider over the Microsoft Graph API."""

    name: ClassVar[str] = "microsoft"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "Microsoft Outlook email provider (Graph API)"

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

    default_auth_strategy: ClassVar[str] = "bearer"

    rate_limit: ClassVar[RateLimit] = RateLimit(rps=25, burst=50)
    degradation_policy: ClassVar[DegradationPolicy] = fail_fast()
    cost_model: ClassVar[ConstantCostModel] = ConstantCostModel(
        per_call_usd=Decimal("0.0")
    )

    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *AbstractEmailProvider.instance_settings,
        InstanceSetting(
            "access_token",
            "An OAuth access token for the Microsoft Graph account",
            env="MICROSOFT_EMAIL_ACCESS_TOKEN",
            secret=True,
            field="api_key",
        ),
        from_email_setting("MICROSOFT_EMAIL_FROM_EMAIL"),
        InstanceSetting(
            "api_url",
            "Microsoft Graph address (a national cloud's endpoint)",
            env="MICROSOFT_EMAIL_API_URL",
            default="https://graph.microsoft.com/v1.0",
        ),
    )

    @classmethod
    def services(cls) -> List[str]:
        return ["email", "outlook", "messaging"]

    @classmethod
    def get_platform_name(cls) -> str:
        return "Microsoft"

    @classmethod
    def _access_token(cls, instance: Optional[ProviderInstanceModel] = None) -> str:
        return cls.setting(instance, "access_token") or ""

    @classmethod
    def _api_url(cls, instance: Optional[ProviderInstanceModel] = None) -> str:
        return cls.destination(
            instance, (cls.setting(instance, "api_url") or "").rstrip("/")
        )

    @staticmethod
    def _authorization(token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @classmethod
    def validate_config(cls, instance: Optional[ProviderInstanceModel] = None) -> bool:
        if not cls._access_token(instance):
            logger.error("Microsoft access token not configured")
            return False
        return True

    @classmethod
    def health_check(cls) -> HealthReport:
        token = cls._access_token()
        if not token:
            return HealthReport(
                HealthStatus.NOT_CONFIGURED, detail="access token not configured"
            )
        try:
            from zephyrex.lib.ProviderHTTPClient import ClientPolicy, get_sync_client

            response = get_sync_client(ClientPolicy(timeout=5.0)).get(
                f"{cls._api_url()}/me", headers=cls._authorization(token)
            )
            status = response.status_code
            if 200 <= status < 300:
                return HealthReport(HealthStatus.OK, detail=f"/me status {status}")
            if 400 <= status < 500:
                return HealthReport(
                    HealthStatus.DEGRADED, detail=f"/me status {status}"
                )
            return HealthReport(HealthStatus.DOWN, detail=f"/me status {status}")
        except Exception as exc:  # noqa: BLE001 — defensive
            return HealthReport(
                HealthStatus.DOWN, detail=f"network error: {type(exc).__name__}"
            )

    @classmethod
    def bond_instance(
        cls, instance: Optional[ProviderInstanceModel]
    ) -> Optional[AbstractProviderInstance_SDK]:
        token = cls._access_token(instance)
        if not token:
            logger.error("Microsoft access token missing")
            return None
        try:
            api_url = cls._api_url(instance)
        except ValueError as refused:
            logger.error(f"Microsoft api_url refused: {refused}")
            return None
        return AbstractProviderInstance_SDK(
            {
                "access_token": token,
                "api_url": api_url,
                "from_email": cls.setting(instance, FROM_EMAIL_SETTING),
            }
        )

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
        """Send an email via the Microsoft Graph /me/sendMail endpoint."""
        validation_error = cls._validate_send_inputs(
            recipient, subject, body, attachments
        )
        if validation_error:
            logger.error(validation_error)
            return validation_error
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            raise TransientExternalError(
                "Failed to send email: could not bond Microsoft instance",
                provider=cls.name,
            )
        cfg = bonded.sdk
        content_type = "HTML" if "<html" in body.lower() else "Text"
        importance_map = {"high": "High", "low": "Low", "normal": "Normal"}
        payload: Dict[str, Any] = {
            "message": {
                "subject": subject,
                "importance": importance_map.get(importance.lower(), "Normal"),
                "body": {"contentType": content_type, "content": body},
                "toRecipients": [{"emailAddress": {"address": recipient}}],
            },
            "saveToSentItems": True,
        }
        # A refusal or an upstream error raises a typed error (its status
        # drives the rotation); the upstream body is never part of the answer.
        await cls._send_http_client().post(
            f"{cfg['api_url']}/me/sendMail",
            headers=cls._authorization(cfg["access_token"]),
            json=payload,
            raw=True,
        )
        return f"Email sent successfully to {recipient}"

    @classmethod
    @ability(name="email_get")
    async def get_emails(
        cls,
        provider_instance: ProviderInstanceModel,
        folder_name: str = "Inbox",
        max_emails: int = 10,
        page_size: int = 10,
    ) -> List[Dict[str, Any]]:
        """List recent messages from a mail folder via Graph."""
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            return []
        cfg = bonded.sdk
        try:
            answer = await cls._send_http_client().get(
                f"{cfg['api_url']}/me/mailFolders/{quote(folder_name, safe='')}"
                "/messages",
                headers=cls._authorization(cfg["access_token"]),
                params={"$top": max_emails, "$orderby": "receivedDateTime desc"},
            )
            out: List[Dict[str, Any]] = []
            for msg in (answer or {}).get("value", []):
                out.append(
                    {
                        "id": msg.get("id"),
                        "from": msg.get("from", {})
                        .get("emailAddress", {})
                        .get("address", ""),
                        "subject": msg.get("subject", ""),
                        "date": msg.get("receivedDateTime", ""),
                        "preview": msg.get("bodyPreview", ""),
                    }
                )
            return out
        except BaseExternalError as e:
            logger.error(f"Error fetching Microsoft emails: {e}")
            return []

    @classmethod
    @ability(name="email_search")
    async def search_emails(
        cls,
        provider_instance: ProviderInstanceModel,
        query: str,
        folder_name: str = "Inbox",
        max_emails: int = 10,
        date_range=None,
    ) -> List[Dict[str, Any]]:
        """Search messages via Graph ``$search``."""
        bonded = cls.bond_instance(provider_instance)
        if not bonded or not bonded.sdk:
            return []
        cfg = bonded.sdk
        try:
            answer = await cls._send_http_client().get(
                f"{cfg['api_url']}/me/messages",
                headers={
                    **cls._authorization(cfg["access_token"]),
                    "ConsistencyLevel": "eventual",
                },
                params={"$search": search_phrase(query), "$top": max_emails},
            )
            out: List[Dict[str, Any]] = []
            for msg in (answer or {}).get("value", []):
                out.append(
                    {
                        "id": msg.get("id"),
                        "from": msg.get("from", {})
                        .get("emailAddress", {})
                        .get("address", ""),
                        "subject": msg.get("subject", ""),
                        "preview": msg.get("bodyPreview", ""),
                    }
                )
            return out
        except BaseExternalError as e:
            logger.error(f"Error searching Microsoft emails: {e}")
            return []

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
        logger.warning("Draft creation is not implemented for the Microsoft provider")
        return "Creating draft emails is not supported"

    @staticmethod
    @ability(name="email_reply")
    async def reply_to_email(provider_instance, message_id, body, attachments=None):
        logger.warning("Replying is not implemented for the Microsoft provider")
        return "Replying to emails is not supported"

    @staticmethod
    @ability(name="email_delete")
    async def delete_email(provider_instance, message_id):
        logger.warning("Deleting is not implemented for the Microsoft provider")
        return "Deleting emails is not supported"

    @staticmethod
    @ability(name="email_attachments")
    async def process_attachments(provider_instance, message_id):
        logger.warning(
            "Attachment processing is not implemented for the Microsoft provider"
        )
        return []

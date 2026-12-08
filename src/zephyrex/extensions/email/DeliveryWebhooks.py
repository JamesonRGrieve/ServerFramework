# SPDX-License-Identifier: AGPL-3.0-or-later
"""A provider's delivery webhooks (bounces, deliveries, opens, ...), as the
email providers that send them take them in.

Each provider names the events it is sent, how one of its rows reads as an
:class:`EmailDeliveryEvent`, and the envelope key its batches come under;
:class:`DeliveryWebhooks` wires them into the ``webhooks``
extension's router, with the provider as the verifier of its own
deliveries. The router calls the provider's ``verify_signature`` before any
handler runs.

A provider whose signature covers only the body (no signed timestamp or
nonce) declares :data:`BODY_REPLAY_WINDOW_SECONDS` and
:func:`body_replay_keys`, so the router accepts one delivery of a given
body per window: a captured delivery, signature and all, cannot be sent
again to repeat its events.

A webhook's signing secret is the operator's: a delivery names no instance,
so it is read from the environment the setting declares
(:func:`webhook_secret_setting`), where the operator's catalogue shows it,
stored as a secret.
"""

import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.email.EXT_EMail import (
    EmailDeliveryEvent,
    dispatch_email_delivery_event,
)
from zephyrex.lib.SignedRequests import one_matches

WEBHOOK_SECRET_SETTING = "webhook_secret"
SHA256_PREFIX = "sha256="
# How long a body-signed delivery is remembered: longer than any provider
# retries the same delivery for.
BODY_REPLAY_WINDOW_SECONDS = 86_400

Coerce = Callable[[Dict[str, Any], str], EmailDeliveryEvent]


def webhook_secret_setting(env: str) -> InstanceSetting:
    """The declared setting for a provider's webhook signing secret, backed
    by the environment variable ``env``."""
    return InstanceSetting(
        WEBHOOK_SECRET_SETTING,
        "The secret the provider signs its delivery webhooks with",
        env=env,
        secret=True,
        optional=True,
    )


def body_signed(secret: Optional[str], provided: Optional[str], body: bytes) -> bool:
    """Whether ``provided`` (hex, an optional ``sha256=`` prefix) is the
    HMAC-SHA256 of ``body`` keyed by ``secret``, compared in constant time.
    False without a secret or a signature."""
    if not secret or not provided:
        return False
    if provided.lower().startswith(SHA256_PREFIX):
        provided = provided[len(SHA256_PREFIX) :]
    expected = hmac.new(secret.encode("utf-8"), body or b"", hashlib.sha256)
    return one_matches(expected.hexdigest(), [provided.lower()])


def body_replay_keys(headers: Any, body: bytes) -> Tuple[int, str]:
    """The router's replay keys for a delivery signed over its body only:
    received now, and the body's digest as its nonce."""
    return int(time.time()), hashlib.sha256(body or b"").hexdigest()


def header(headers: Optional[Dict[str, str]], name: str) -> str:
    """The value of the header ``name`` (any case), or empty."""
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if key.lower() == wanted:
            return value or ""
    return ""


def event_time(value: Any) -> Optional[float]:
    """A row's timestamp as Unix seconds, or None when it has none."""
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def delivery_rows(payload: Any, envelope: str) -> List[Dict[str, Any]]:
    """The rows of a delivery: a list of them, one row, or a batch under
    the ``envelope`` key."""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        batch = payload.get(envelope)
        if isinstance(batch, list):
            return [row for row in batch if isinstance(row, dict)]
        return [payload]
    return []


class _EmailExtension:
    """``webhook_handler``'s extension: it reads only the name, so pinning
    it here keeps registration independent of ``EXT_EMail``'s load order."""

    extension_name = "email"


@dataclass(frozen=True)
class DeliveryWebhooks:
    """A provider's delivery webhooks: the events it is sent, how one of its
    rows reads as an :class:`EmailDeliveryEvent`, and the key its batches
    come under."""

    provider: Type[Any]
    events: Tuple[str, ...]
    coerce: Coerce
    envelope: str = "events"

    async def dispatch(self, payload: Any, fallback_event: str) -> None:
        """Each row of ``payload`` through the delivery hook bus, as the
        event it names (``event``, else ``type``), else ``fallback_event``."""
        for row in delivery_rows(payload, self.envelope):
            event_type = row.get("event") or row.get("type") or fallback_event
            await dispatch_email_delivery_event(self.coerce(row, event_type))

    def register(self) -> None:
        """Wire the webhooks: one handler per event, and the provider as the
        verifier of its deliveries. Idempotent; nothing when the optional
        ``webhooks`` extension is not installed."""
        try:
            from zephyrex.extensions.webhooks import WebhookContext, webhook_handler
            from zephyrex.extensions.webhooks.BLL_Webhooks import _PROVIDER_CLASSES
        except ImportError:
            return

        name = self.provider.name
        for event_name in self.events:

            @webhook_handler(_EmailExtension, provider=name, event=event_name)
            async def _handler(ctx: WebhookContext, _event: str = event_name) -> None:
                await self.dispatch(ctx.payload, _event)

        _PROVIDER_CLASSES[("email", name)] = self.provider

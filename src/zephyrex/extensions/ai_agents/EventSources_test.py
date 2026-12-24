# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook and email triggers, fired the way they are in production.

Webhook calls are real HTTP requests to the app, signed with the secret the
app handed out; mail is a real RFC 5322 message parsed and handed to the
email extension's inbound hook point. A turn that thinks does so on a real
provider instance calling a real local model server.

Before these, a trigger could listen only to conversation messages: there
was no webhook endpoint, no inbound mail path, and no secret or address for
either."""

import json
import time
import uuid
from email.message import EmailMessage
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    EMAIL_DOMAIN_SETTING,
    AgentManager,
    InvocationInstanceManager,
    InvocationTriggerManager,
    InvocationTriggerModel,
    ProviderInstanceAgentManager,
    fire_email_triggers,
)
from zephyrex.extensions.ai_agents.EventSources import (
    MAX_WEBHOOK_BODY_BYTES,
    receive_email,
    receive_webhook,
    webhook_signature,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_agents.PinnedInstances_test import (
    ModelServer,
    model_instance,
)
from zephyrex.extensions.email.EXT_EMail import EXT_EMail
from zephyrex.extensions.email.InboundEmail import (
    InboundEmail,
    inbound_email_listeners,
    receive_inbound_email,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.lib.SecretEncryption import decrypt_secret
from zephyrex.lib.SignedRequests import (
    REPLAY_WINDOW_SECONDS,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
)
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

DOMAIN = "agents.example.test"
INSTRUCTIONS = "Triage what arrives."


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def signed(secret: str, body: bytes, timestamp: Optional[int] = None) -> Dict[str, str]:
    moment = str(int(time.time()) if timestamp is None else timestamp)
    return {
        TIMESTAMP_HEADER: moment,
        SIGNATURE_HEADER: webhook_signature(secret, moment, body),
        "Content-Type": "application/json",
    }


class EventTriggers(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def _agent(self, owner: Any, model_registry: Any) -> Any:
        return AgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")

    def _trigger(
        self, owner: Any, model_registry: Any, agent: Any, **fields: Any
    ) -> Any:
        return InvocationTriggerManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(
            agent_id=agent.id,
            invocation_type="event",
            invocation_payload=INSTRUCTIONS,
            **fields,
        )

    def _turns(self, owner: Any, model_registry: Any, agent: Any) -> List[Any]:
        return InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).list(agent_id=agent.id)


class TestWebhookTriggers(EventTriggers):
    def _webhook(self, server: Any, owner: Any, model_registry: Any, agent: Any):
        trigger = self._trigger(owner, model_registry, agent, event_source="webhook")
        made = server.post(
            f"/v1/invocation-trigger/{trigger.id}/webhook-secret", headers=auth(owner)
        )
        assert made.status_code == 200, made.text
        return trigger, made.json()["secret"]

    def _call(self, server: Any, trigger_id: str, body: bytes, headers: Dict[str, str]):
        return server.post(
            f"/v1/invocation-trigger/{trigger_id}/webhook",
            content=body,
            headers=headers,
        )

    def test_the_secret_is_shown_once_and_kept_encrypted(
        self, server, admin_a, admin_b, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        shown = server.get(
            f"/v1/invocation-trigger/{trigger.id}", headers=auth(admin_a)
        )
        assert shown.status_code == 200, shown.text
        assert secret not in shown.text and "webhook_secret" not in shown.text
        [row] = InvocationTriggerModel.DB(model_registry.DB.manager.Base).list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            return_type="dto",
            override_dto=InvocationTriggerModel,
            id=trigger.id,
        )
        assert row.webhook_secret != secret
        assert decrypt_secret(row.webhook_secret) == secret
        stolen = server.post(
            f"/v1/invocation-trigger/{trigger.id}/webhook-secret", headers=auth(admin_b)
        )
        assert stolen.status_code == 404, stolen.text

    def test_a_secret_cannot_be_written_by_a_user(self, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        triggers = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        trigger = triggers.create(
            agent_id=agent.id,
            invocation_type="event",
            event_source="webhook",
            webhook_secret="chosen",
        )
        triggers.update(trigger.id, webhook_secret="chosen")
        [row] = InvocationTriggerModel.DB(model_registry.DB.manager.Base).list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            return_type="dto",
            override_dto=InvocationTriggerModel,
            id=trigger.id,
        )
        assert row.webhook_secret is None

    def test_only_a_webhook_trigger_has_a_secret(self, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        timer = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(agent_id=agent.id, invocation_type="timer", interval_seconds=60)
        with pytest.raises(HTTPException) as refused:
            InvocationTriggerManager(
                requester_id=admin_a.id, model_registry=model_registry
            ).rotate_webhook_secret(timer.id)
        assert refused.value.status_code == 422

    def test_a_signed_call_fires_the_owners_turn(
        self, server, admin_a, admin_b, model_registry, local_http_server
    ):
        models = ModelServer(local_http_server, ["hooked"])
        agent = self._agent(admin_a, model_registry)
        ProviderInstanceAgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(
            agent_id=agent.id,
            provider_instance_id=model_instance(
                model_registry, admin_a, models.base_url("hooked")
            ).id,
        )
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        body = json.dumps({"event": "build.failed", "id": 7}).encode()
        # A token the call happens to carry is never used: the turn is the
        # agent's owner's.
        headers = {**signed(secret, body), **auth(admin_b)}
        fired = self._call(server, trigger.id, body, headers)
        assert fired.status_code == 200, fired.text
        assert fired.json()["status"] == "succeeded"
        [turn] = self._turns(admin_a, model_registry, agent)
        assert turn.id == fired.json()["invocation_instance_id"]
        assert turn.user_id == admin_a.id
        assert turn.invocation_trigger_id == trigger.id
        assert turn.payload == f"{INSTRUCTIONS}\n\n{body.decode()}"
        assert models.called() == ["hooked"]
        counted = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).get(id=trigger.id)
        assert counted.fire_count == 1 and counted.last_fired_at is not None

    def test_unsigned_calls_are_401_and_fire_nothing(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        timer = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(agent_id=agent.id, invocation_type="timer", interval_seconds=60)
        body = b'{"event": "x"}'
        stale = int(time.time()) - REPLAY_WINDOW_SECONDS - 60
        for trigger_id, headers in (
            (trigger.id, {}),
            (trigger.id, signed("not the secret", body)),
            (trigger.id, signed(secret, b"other body")),
            (trigger.id, signed(secret, body, timestamp=stale)),
            (trigger.id, {**signed(secret, body), TIMESTAMP_HEADER: "soon"}),
            (str(uuid.uuid4()), signed(secret, body)),
            (timer.id, signed(secret, body)),
        ):
            refused = self._call(server, trigger_id, body, headers)
            assert refused.status_code == 401, (trigger_id, headers, refused.text)
        assert self._turns(admin_a, model_registry, agent) == []

    def test_a_replayed_call_is_401(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        body = b'{"event": "once"}'
        headers = signed(secret, body)
        assert self._call(server, trigger.id, body, headers).status_code == 200
        replayed = self._call(server, trigger.id, body, headers)
        assert replayed.status_code == 401, replayed.text
        assert len(self._turns(admin_a, model_registry, agent)) == 1

    def test_a_rotated_secret_retires_the_old_one(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        trigger, old = self._webhook(server, admin_a, model_registry, agent)
        server.post(
            f"/v1/invocation-trigger/{trigger.id}/webhook-secret", headers=auth(admin_a)
        )
        body = b"{}"
        assert (
            self._call(server, trigger.id, body, signed(old, body)).status_code == 401
        )

    def test_an_oversized_body_is_413(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        body = json.dumps({"pad": "x" * MAX_WEBHOOK_BODY_BYTES}).encode()
        response = self._call(server, trigger.id, body, signed(secret, body))
        assert response.status_code == 413, response.text
        assert self._turns(admin_a, model_registry, agent) == []

    async def test_a_chunked_oversized_body_is_413_before_it_is_all_read(
        self, server, admin_a, model_registry
    ):
        """With no Content-Length (chunked transfer) the whole body was read
        into memory before its size was checked."""
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        half = MAX_WEBHOOK_BODY_BYTES // 2 + 1
        sent = 64

        def streamed() -> Iterator[bytes]:
            for _ in range(sent):
                yield b"x" * half

        chunks = streamed()
        read = 0

        async def receive() -> Dict[str, Any]:
            nonlocal read
            read += 1
            return {
                "type": "http.request",
                "body": next(chunks),
                "more_body": read < sent,
            }

        headers = signed(secret, b"")
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/v1/invocation-trigger/{trigger.id}/webhook",
                "headers": [
                    (k.lower().encode(), v.encode()) for k, v in headers.items()
                ],
            },
            receive,
        )
        with pytest.raises(HTTPException) as refused:
            await receive_webhook(model_registry, trigger.id, request)
        assert refused.value.status_code == 413
        assert refused.value.detail == (
            f"A webhook body is at most {MAX_WEBHOOK_BODY_BYTES} bytes"
        )
        # Two chunks put it past the cap; nothing after them was read.
        assert read == 2
        assert self._turns(admin_a, model_registry, agent) == []

    def test_a_disabled_trigger_is_409(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).update(trigger.id, enabled=False)
        body = b"{}"
        response = self._call(server, trigger.id, body, signed(secret, body))
        assert response.status_code == 409, response.text
        assert self._turns(admin_a, model_registry, agent) == []

    def test_a_deleted_trigger_is_401(self, server, admin_a, model_registry):
        # Deleting the trigger is how a leaked secret is revoked.
        agent = self._agent(admin_a, model_registry)
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).delete(trigger.id)
        body = b"{}"
        response = self._call(server, trigger.id, body, signed(secret, body))
        assert response.status_code == 401, response.text
        assert self._turns(admin_a, model_registry, agent) == []

    def test_calls_are_rate_limited(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        trigger, _ = self._webhook(server, admin_a, model_registry, agent)
        statuses = [
            self._call(server, trigger.id, b"{}", {}).status_code for _ in range(61)
        ]
        assert statuses[:60] == [401] * 60
        assert statuses[60] == 429

    def test_query_probes_flat_with_unrelated_data(
        self, server, admin_a, model_registry, local_http_server
    ):
        """Rotating a webhook's secret, firing it, taking a turn and reading
        a turn's tree read the trigger, its agent and the turn, however many
        other triggers, turns and activities there are."""
        models = ModelServer(local_http_server, ["probed"])
        agent = self._agent(admin_a, model_registry)
        ProviderInstanceAgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(
            agent_id=agent.id,
            provider_instance_id=model_instance(
                model_registry, admin_a, models.base_url("probed")
            ).id,
        )
        trigger, secret = self._webhook(server, admin_a, model_registry, agent)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.key in QUERY_PROBES
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        metadata = server.app.state.model_registry.database_manager.Base.metadata
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=None,
                headers=auth(admin_a),
                extra={"trigger": trigger.id, "secret": secret, "agent": agent.id},
            ),
            server.app.state.model_registry.database_manager.engine,
            extension_tables(metadata, "ai_agents"),
        )


def _probe_rotate(context: ProbeContext) -> Any:
    rotated = context.server.post(
        f"/v1/invocation-trigger/{context.extra['trigger']}/webhook-secret",
        headers=context.headers,
    )
    assert rotated.status_code == 200, rotated.text
    context.extra["secret"] = rotated.json()["secret"]
    return rotated


def _probe_fire(context: ProbeContext) -> Any:
    # A new body each call: the same signature twice is a replay (401).
    body = json.dumps({"event": "probe", "id": uuid.uuid4().hex}).encode()
    reset_rate_limit_counts()
    fired = context.server.post(
        f"/v1/invocation-trigger/{context.extra['trigger']}/webhook",
        content=body,
        headers=signed(context.extra["secret"], body),
    )
    assert fired.status_code == 200, fired.text
    return fired


def _probe_turn(context: ProbeContext) -> Any:
    turned = context.server.post(
        f"/v1/agent/{context.extra['agent']}/turn",
        json={"payload": "probe"},
        headers=context.headers,
    )
    assert turned.status_code == 200, turned.text
    return turned


# A new turn each call: a turn's own activities are what its tree reads.
def _probe_hierarchy(context: ProbeContext) -> Any:
    turn = _probe_turn(context).json()["id"]
    return context.server.get(
        f"/v1/activity/hierarchy/{turn}", headers=context.headers
    )


QUERY_PROBES = {
    "InvocationTriggerManager.webhook_secret_route": _probe_rotate,
    "InvocationTriggerManager.webhook_route": _probe_fire,
    "AgentManager.turn_route": _probe_turn,
    "ActivityManager.hierarchy_route": _probe_hierarchy,
}


class TestEmailTriggers(EventTriggers):
    @pytest.fixture
    def domain(self, set_env: Any) -> str:
        set_env(EMAIL_DOMAIN_SETTING, DOMAIN)
        return DOMAIN

    def _mail(
        self, to: str, sender: str = "ops@example.org", subject: str = "Disk full"
    ) -> InboundEmail:
        message = EmailMessage()
        message["From"] = f"Ops <{sender}>"
        message["To"] = to
        message["Subject"] = subject
        message["Message-ID"] = f"<{uuid.uuid4()}@example.org>"
        message.set_content("The disk on db-2 is at 98%.")
        return InboundEmail.parse(message.as_bytes())

    def test_an_email_trigger_needs_the_domain(self, admin_a, model_registry, set_env):
        set_env(EMAIL_DOMAIN_SETTING, "")
        agent = self._agent(admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._trigger(admin_a, model_registry, agent, event_source="email")
        assert refused.value.status_code == 422

    def test_the_address_is_the_servers(self, admin_a, model_registry, domain):
        agent = self._agent(admin_a, model_registry)
        trigger = self._trigger(
            admin_a,
            model_registry,
            agent,
            event_source="email",
            email_address=f"ceo@{domain}",
        )
        assert trigger.email_address.endswith(f"@{domain}")
        assert trigger.email_address != f"ceo@{domain}"
        moved = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).update(trigger.id, email_address=f"ceo@{domain}")
        assert moved.email_address == trigger.email_address

    @pytest.mark.parametrize(
        "event_filter",
        ["not json", "[]", '{"to": "x"}', '{"from": 3}', '{"subject": ""}'],
    )
    def test_a_bad_filter_is_422(self, event_filter, admin_a, model_registry, domain):
        agent = self._agent(admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._trigger(
                admin_a,
                model_registry,
                agent,
                event_source="email",
                event_filter=event_filter,
            )
        assert refused.value.status_code == 422

    async def test_mail_to_the_address_fires_the_owners_turn(
        self, admin_a, model_registry, domain
    ):
        agent = self._agent(admin_a, model_registry)
        trigger = self._trigger(
            admin_a,
            model_registry,
            agent,
            event_source="email",
            event_filter=json.dumps({"from": "@example.org", "subject": "disk"}),
        )
        mail = self._mail(f"Agent <{trigger.email_address.upper()}>")
        assert await receive_inbound_email(model_registry, mail) == 1
        [turn] = self._turns(admin_a, model_registry, agent)
        assert turn.user_id == admin_a.id
        assert turn.invocation_trigger_id == trigger.id
        assert turn.payload.startswith(f"{INSTRUCTIONS}\n\nAn email arrived.")
        assert "Subject: Disk full" in turn.payload
        assert "db-2 is at 98%" in turn.payload
        counted = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).get(id=trigger.id)
        assert counted.fire_count == 1

    async def test_mail_the_filter_refuses_fires_nothing(
        self, admin_a, model_registry, domain
    ):
        agent = self._agent(admin_a, model_registry)
        trigger = self._trigger(
            admin_a,
            model_registry,
            agent,
            event_source="email",
            event_filter=json.dumps({"from": "boss@example.org"}),
        )
        await receive_inbound_email(model_registry, self._mail(trigger.email_address))
        await receive_inbound_email(
            model_registry,
            self._mail(trigger.email_address, sender="boss@example.org.evil"),
        )
        assert self._turns(admin_a, model_registry, agent) == []

    async def test_mail_wakes_only_the_triggers_it_is_for(
        self, admin_a, admin_b, model_registry, domain
    ):
        mine = self._agent(admin_a, model_registry)
        theirs = self._agent(admin_b, model_registry)
        my_trigger = self._trigger(admin_a, model_registry, mine, event_source="email")
        self._trigger(admin_b, model_registry, theirs, event_source="email")
        off = self._trigger(admin_a, model_registry, mine, event_source="email")
        InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).update(off.id, enabled=False)
        await receive_inbound_email(
            model_registry,
            self._mail(f"{my_trigger.email_address}, {off.email_address}"),
        )
        assert [
            t.invocation_trigger_id for t in self._turns(admin_a, model_registry, mine)
        ] == [my_trigger.id]
        assert self._turns(admin_b, model_registry, theirs) == []

    async def test_mail_to_a_deleted_trigger_fires_nothing(
        self, admin_a, model_registry, domain
    ):
        agent = self._agent(admin_a, model_registry)
        trigger = self._trigger(admin_a, model_registry, agent, event_source="email")
        InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).delete(trigger.id)
        fired = await receive_email(model_registry, self._mail(trigger.email_address))
        assert fired == []
        assert self._turns(admin_a, model_registry, agent) == []


class TestMailToAnAppWithoutAgents(ExtensionServerMixin):
    """This module imports ai_agents, which registers its inbound listener
    for the whole process, as ai_chains' import of it does. An app that
    loads the email extension but not ai_agents awaited that listener and
    counted it as taking every message it received."""

    extension_class = EXT_EMail

    async def test_its_mail_reaches_no_agent_listener_and_is_not_counted(
        self, model_registry
    ):
        assert EXT_AI_Agents.name not in model_registry.loaded_extension_names()
        assert fire_email_triggers not in inbound_email_listeners(model_registry)
        mail = InboundEmail(
            message_id="<m@example.org>",
            sender="ops@example.org",
            recipients=[f"agent@{DOMAIN}"],
            subject="Disk full",
        )
        assert await receive_inbound_email(model_registry, mail) == 0

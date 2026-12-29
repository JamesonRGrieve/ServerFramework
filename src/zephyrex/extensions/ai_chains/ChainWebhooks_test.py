# SPDX-License-Identifier: AGPL-3.0-or-later
"""A chain or a prompt started from outside: real signed HTTP calls to the
app, with the secret the app handed out. The model is the one substituted
boundary (``ScriptedChat``)."""

import json
import uuid
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ai_agents.EventSources_test import signed
from zephyrex.extensions.ai_chains import BLL_AI_ChainWebhooks
from zephyrex.extensions.ai_chains.BLL_AI_Chains import ChainManager, ChainRunManager
from zephyrex.extensions.ai_chains.BLL_AI_ChainWebhooks import (
    ChainWebhookManager,
    ChainWebhookModel,
)
from zephyrex.extensions.ai_chains.chain_fixtures_test import (
    ChainFixtures,
    ScriptedChat,
)
from zephyrex.extensions.ExternalErrors import TransientExternalError
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.lib.SecretEncryption import decrypt_secret
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import live_row, root_update
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

WEBHOOKS = "/v1/chain-webhook"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestChainWebhooks(ChainFixtures):
    @pytest.fixture(autouse=True)
    def fresh_rate_limit(self) -> Iterator[None]:
        reset_rate_limit_counts()
        yield
        reset_rate_limit_counts()

    @pytest.fixture
    def chain(self, admin_a, model_registry) -> Any:
        """admin_a's chain that greets ``who``."""
        chain = self._chain(admin_a, model_registry)
        self._step(
            admin_a,
            model_registry,
            chain,
            "greet",
            "set",
            1,
            expression="'hello ' + who",
            variable="greeting",
        )
        return chain

    def _make(self, server: Any, user: Any, **fields: Any) -> Any:
        return server.post(WEBHOOKS, json={"chain_webhook": fields}, headers=auth(user))

    def _webhook(self, server: Any, user: Any, **fields: Any) -> Tuple[str, str]:
        made = self._make(server, user, **fields)
        assert made.status_code == 201, made.text
        webhook_id = made.json()["chain_webhook"]["id"]
        secret = server.post(f"{WEBHOOKS}/{webhook_id}/secret", headers=auth(user))
        assert secret.status_code == 200, secret.text
        return webhook_id, secret.json()["secret"]

    def _fire(
        self,
        server: Any,
        webhook_id: str,
        secret: str,
        sent: Any,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """As another server: no session of ours."""
        server.cookies.clear()
        body = sent if isinstance(sent, bytes) else json.dumps(sent).encode()
        return server.post(
            f"{WEBHOOKS}/{webhook_id}/fire",
            content=body,
            headers=signed(secret, body) if headers is None else headers,
        )

    def _runs(self, user: Any, model_registry: Any, chain: Any) -> Any:
        return self._m(ChainRunManager, user, model_registry).list(chain_id=chain.id)

    def _row(self, model_registry: Any, webhook_id: str) -> ChainWebhookModel:
        row = live_row(
            ChainWebhookModel, model_registry, where=lambda db: [db.id == webhook_id]
        )
        assert row is not None
        return row

    def test_a_signed_call_runs_the_chain_as_its_owner(
        self, server, admin_a, admin_b, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        body = json.dumps({"who": "Ada"}).encode()
        # A token the call happens to carry is never used.
        headers = {**signed(secret, body), **auth(admin_b)}
        fired = self._fire(server, webhook_id, secret, body, headers)
        assert fired.status_code == 200, fired.text
        [run] = self._runs(admin_a, model_registry, chain)
        assert fired.json() == {
            "status": "succeeded",
            "chain_run_id": run.id,
            "answer": None,
        }
        assert run.user_id == admin_a.id
        assert run.variables["greeting"] == "hello Ada"
        counted = self._row(model_registry, webhook_id)
        assert counted.fire_count == 1 and counted.last_fired_at is not None

    def test_a_signed_call_runs_a_prompt_and_gets_its_answer(
        self, server, admin_a, model_registry, monkeypatch
    ):
        chat = ScriptedChat("Bonjour")
        monkeypatch.setattr(BLL_AI_ChainWebhooks, "ai_chat", chat)
        prompt = self._prompt(admin_a, model_registry, "Translate {TEXT}, {TIMES}x")
        webhook_id, secret = self._webhook(server, admin_a, prompt_id=prompt.id)
        fired = self._fire(server, webhook_id, secret, {"TEXT": "Hello", "TIMES": 2})
        assert fired.status_code == 200, fired.text
        assert fired.json()["answer"] == "Bonjour"
        [call] = chat.calls
        assert call["requester_id"] == admin_a.id
        assert call["messages"][0]["content"] == "Translate Hello, 2x"
        missing = self._fire(server, webhook_id, secret, {"TEXT": "Hello"})
        assert missing.status_code == 422 and "TIMES" in missing.text
        assert len(chat.calls) == 1

    def test_why_the_model_failed_is_not_the_callers(
        self, server, admin_a, model_registry, monkeypatch
    ):
        failing = ScriptedChat(TransientExternalError("key of acme refused"))
        monkeypatch.setattr(BLL_AI_ChainWebhooks, "ai_chat", failing)
        prompt = self._prompt(admin_a, model_registry, "Hi")
        webhook_id, secret = self._webhook(server, admin_a, prompt_id=prompt.id)
        fired = self._fire(server, webhook_id, secret, {})
        assert fired.status_code == 502 and "acme" not in fired.text

    def test_what_is_not_signed_starts_nothing(
        self, server, admin_a, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        no_secret = self._make(server, admin_a, chain_id=chain.id).json()
        body = b'{"who": "x"}'
        for target, headers in (
            (webhook_id, {}),
            (webhook_id, signed("not the secret", body)),
            (webhook_id, signed(secret, b"other")),
            (webhook_id, signed(secret, body, timestamp=1)),
            (str(uuid.uuid4()), signed(secret, body)),
            (no_secret["chain_webhook"]["id"], signed("", body)),
        ):
            refused = self._fire(server, target, secret, body, headers)
            assert refused.status_code == 401, (target, headers, refused.text)
        assert self._runs(admin_a, model_registry, chain) == []

    def test_a_replay_or_a_retired_secret_is_401(self, server, admin_a, chain):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        body = b'{"who": "x"}'
        headers = signed(secret, body)
        assert self._fire(server, webhook_id, secret, body, headers).status_code == 200
        assert self._fire(server, webhook_id, secret, body, headers).status_code == 401
        server.post(f"{WEBHOOKS}/{webhook_id}/secret", headers=auth(admin_a))
        assert self._fire(server, webhook_id, secret, {"who": "y"}).status_code == 401

    @pytest.mark.parametrize("body", [b"[]", b"not json", b'{"a": NaN}', b"\xff"])
    def test_a_body_that_is_no_json_object_starts_nothing(
        self, body, server, admin_a, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        refused = self._fire(server, webhook_id, secret, body)
        assert refused.status_code in (400, 422), refused.text
        assert self._runs(admin_a, model_registry, chain) == []

    def test_a_disabled_webhook_or_owner_starts_nothing(
        self, server, admin_a, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        root_update(ChainWebhookModel, model_registry, webhook_id, enabled=False)
        assert self._fire(server, webhook_id, secret, {"who": "x"}).status_code == 409
        root_update(ChainWebhookModel, model_registry, webhook_id, enabled=True)
        root_update(UserModel, model_registry, admin_a.id, active=False)
        try:
            refused = self._fire(server, webhook_id, secret, {"who": "y"})
        finally:
            root_update(UserModel, model_registry, admin_a.id, active=True)
        assert refused.status_code == 409, refused.text
        assert self._runs(admin_a, model_registry, chain) == []

    def test_a_deleted_chain_starts_nothing(
        self, server, admin_a, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        self._m(ChainManager, admin_a, model_registry).delete(chain.id)
        refused = self._fire(server, webhook_id, secret, {"who": "x"})
        assert refused.status_code == 404, refused.text
        assert self._row(model_registry, webhook_id).fire_count == 0

    def test_it_names_one_thing_its_maker_may_run(
        self, server, admin_a, admin_b, model_registry, chain
    ):
        prompt = self._prompt(admin_a, model_registry, "Hi")
        both = self._make(server, admin_a, chain_id=chain.id, prompt_id=prompt.id)
        neither = self._make(server, admin_a)
        assert both.status_code == neither.status_code == 422
        for target in ({"chain_id": chain.id}, {"prompt_id": prompt.id}):
            refused = self._make(server, admin_b, **target)
            assert refused.status_code == 404, refused.text

    def test_the_server_s_own_accounts_own_none(self, admin_a, model_registry, chain):
        """A call from outside runs as the owner: never as ROOT."""
        root = SimpleNamespace(id=env("ROOT_ID"))
        webhooks = self._m(ChainWebhookManager, root, model_registry)
        with pytest.raises(HTTPException) as refused:
            webhooks.create(chain_id=chain.id)
        assert refused.value.status_code == 403
        made = webhooks.create(chain_id=chain.id, user_id=admin_a.id)
        assert made.user_id == admin_a.id

    def test_the_secret_is_the_owners_alone_and_kept_encrypted(
        self, server, admin_a, admin_b, model_registry, chain
    ):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        stored = self._row(model_registry, webhook_id).secret
        assert stored not in (None, secret) and decrypt_secret(stored) == secret
        shown = server.get(f"{WEBHOOKS}/{webhook_id}", headers=auth(admin_a))
        assert shown.status_code == 200, shown.text
        assert secret not in shown.text and str(stored) not in shown.text
        stolen = server.post(f"{WEBHOOKS}/{webhook_id}/secret", headers=auth(admin_b))
        assert stolen.status_code == 404, stolen.text
        chosen = self._make(server, admin_a, chain_id=chain.id, secret="chosen")
        if chosen.status_code == 201:
            made = chosen.json()["chain_webhook"]["id"]
            assert self._row(model_registry, made).secret is None

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, chain):
        webhook_id, secret = self._webhook(server, admin_a, chain_id=chain.id)
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=None,
                headers=auth(admin_a),
                extra={"webhook": webhook_id, "secret": secret},
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "ai_chains"),
        )


def _probe_secret(context: ProbeContext) -> Any:
    rotated = context.server.post(
        f"{WEBHOOKS}/{context.extra['webhook']}/secret", headers=context.headers
    )
    assert rotated.status_code == 200, rotated.text
    context.extra["secret"] = rotated.json()["secret"]
    return rotated


def _probe_fire(context: ProbeContext) -> Any:
    # A new body each call: the same signature twice is a replay (401).
    body = json.dumps({"who": uuid.uuid4().hex}).encode()
    reset_rate_limit_counts()
    fired = context.server.post(
        f"{WEBHOOKS}/{context.extra['webhook']}/fire",
        content=body,
        headers=signed(context.extra["secret"], body),
    )
    assert fired.status_code == 200, fired.text
    return fired


QUERY_PROBES = {
    "ChainWebhookManager.secret_route": _probe_secret,
    "ChainWebhookManager.fire_route": _probe_fire,
}

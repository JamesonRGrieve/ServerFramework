# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MFA action verbs answer exactly as they did as custom_routes entries
(item 15 moved them to typed @custom_route methods): the same paths, verbs,
statuses and bodies, a list for new recovery codes and 204 with no body for
a delete. A body may be absent; a numeric code is taken as its digits."""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    MultifactorMethodManager,
    MultifactorMethodType,
)
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

pyotp = pytest.importorskip("pyotp")

MFA = "/v1/user/mfa"


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestMFARouteShapes(ExtensionServerMixin):
    extension_class = EXT_Auth_MFA

    def _user_and_method(self, server: Any) -> Any:
        user = create_user(server, email=f"shape_{uuid.uuid4().hex[:8]}@example.com")
        manager = MultifactorMethodManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )
        method = manager.create(method_type=MultifactorMethodType.TOTP)
        return user, method

    def test_the_verbs_answer_as_before(self, server: Any) -> None:
        user, method = self._user_and_method(server)
        base = f"{MFA}/{method.id}"

        provisioning = server.get(f"{base}/totp/provisioning", headers=_bearer(user))
        assert provisioning.status_code == 200, provisioning.text
        assert set(provisioning.json()) == {"provisioning_uri", "secret"}
        totp = pyotp.TOTP(provisioning.json()["secret"])

        verified = server.post(
            f"{base}/verify", json={"code": totp.now()}, headers=_bearer(user)
        )
        assert verified.status_code == 200, verified.text
        assert verified.json() == {"verified": True}

        generated = server.post(
            f"{base}/recovery/generate", json={"count": 3}, headers=_bearer(user)
        )
        assert generated.status_code == 200, generated.text
        codes = generated.json()
        assert isinstance(codes, list) and len(codes) == 3
        assert all(isinstance(code, str) for code in codes)

        recovered = server.post(
            f"{base}/recovery/verify", json={"code": codes[0]}, headers=_bearer(user)
        )
        assert recovered.status_code == 200, recovered.text
        assert recovered.json() == {"verified": True}

        disabled = server.post(
            f"{base}/disable", json={"code": codes[1]}, headers=_bearer(user)
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json() == {"disabled": True}

        deleted = server.post(
            f"{base}/delete", json={"code": codes[2]}, headers=_bearer(user)
        )
        assert deleted.status_code == 204, deleted.text
        assert deleted.content == b""

    def test_recovery_codes_default_to_ten_without_a_body(self, server: Any) -> None:
        user, method = self._user_and_method(server)
        generated = server.post(
            f"{MFA}/{method.id}/recovery/generate", headers=_bearer(user)
        )
        assert generated.status_code == 200, generated.text
        assert len(generated.json()) == 10

    def test_an_abandoned_enrolment_deletes_without_a_body(self, server: Any) -> None:
        user, method = self._user_and_method(server)
        deleted = server.post(f"{MFA}/{method.id}/delete", headers=_bearer(user))
        assert deleted.status_code == 204, deleted.text
        assert deleted.content == b""

    def test_a_verified_method_needs_its_code_to_be_disabled(self, server: Any) -> None:
        user, method = self._user_and_method(server)
        base = f"{MFA}/{method.id}"
        secret = server.get(f"{base}/totp/provisioning", headers=_bearer(user)).json()[
            "secret"
        ]
        code = pyotp.TOTP(secret).now()
        assert server.post(
            f"{base}/verify", json={"code": code}, headers=_bearer(user)
        ).json() == {"verified": True}
        refused = server.post(f"{base}/disable", json={}, headers=_bearer(user))
        assert refused.status_code == 403, refused.text
        assert refused.json() == {"detail": "A current MFA code is required"}

    def test_the_verbs_need_a_session(self, server: Any) -> None:
        for method, path in (
            ("get", "/totp/provisioning"),
            ("post", "/verify"),
            ("post", "/send"),
            ("post", "/recovery/generate"),
            ("post", "/recovery/verify"),
            ("post", "/disable"),
            ("post", "/delete"),
        ):
            response = getattr(server, method)(f"{MFA}/{uuid.uuid4()}{path}")
            assert response.status_code == 401, (path, response.text)


# Query probes (zephyrex.testing.QueryProbes). Disabling and deleting take a
# fresh method each call, and so does verifying (a verified method's seed is
# never shown again); the rest share one unverified TOTP method, and each
# recovery check generates the code it uses.
def _probe_method(context: ProbeContext) -> str:
    manager = MultifactorMethodManager(
        requester_id=context.user.id,
        model_registry=context.server.app.state.model_registry,
    )
    return str(manager.create(method_type=MultifactorMethodType.TOTP).id)


def _probe_shared(context: ProbeContext) -> str:
    if "method" not in context.extra:
        context.extra["method"] = _probe_method(context)
    method: str = context.extra["method"]
    return method


def _probe_provisioning(context: ProbeContext) -> Any:
    return context.server.get(
        f"{MFA}/{_probe_shared(context)}/totp/provisioning", headers=context.headers
    )


def _probe_verify(context: ProbeContext) -> Any:
    # A fresh method each call: a verified method's seed is never shown again.
    base = f"{MFA}/{_probe_method(context)}"
    provisioning = context.server.get(
        f"{base}/totp/provisioning", headers=context.headers
    )
    secret = provisioning.json()["secret"]
    return context.server.post(
        f"{base}/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=context.headers,
    )


def _probe_generate(context: ProbeContext) -> Any:
    return context.server.post(
        f"{MFA}/{_probe_shared(context)}/recovery/generate",
        json={"count": 10},
        headers=context.headers,
    )


def _probe_recovery(context: ProbeContext) -> Any:
    base = f"{MFA}/{_probe_shared(context)}"
    generated = context.server.post(
        f"{base}/recovery/generate", json={"count": 1}, headers=context.headers
    )
    assert generated.status_code == 200, generated.text
    return context.server.post(
        f"{base}/recovery/verify",
        json={"code": generated.json()[0]},
        headers=context.headers,
    )


def _probe_disable(context: ProbeContext) -> Any:
    return context.server.post(
        f"{MFA}/{_probe_method(context)}/disable", json={}, headers=context.headers
    )


def _probe_delete(context: ProbeContext) -> Any:
    return context.server.post(
        f"{MFA}/{_probe_method(context)}/delete", json={}, headers=context.headers
    )


QUERY_PROBES = {
    "MultifactorMethodManager.totp_provisioning_route": _probe_provisioning,
    "MultifactorMethodManager.verify_mfa_code_route": _probe_verify,
    "MultifactorMethodManager.generate_recovery_codes_route": _probe_generate,
    "MultifactorMethodManager.verify_recovery_code_route": _probe_recovery,
    "MultifactorMethodManager.disable_route": _probe_disable,
    "MultifactorMethodManager.delete_route": _probe_delete,
}


class TestMFAQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Auth_MFA

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Each MFA verb reads its own method and codes, however many other
        methods and recovery codes there are."""
        prober = create_user(server, email=f"probe_{uuid.uuid4().hex[:8]}@example.com")
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "MultifactorMethodManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=prober,
                team=None,
                entity=None,
                headers=_bearer(prober),
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "auth_mfa"),
        )

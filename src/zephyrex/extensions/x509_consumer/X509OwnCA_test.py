# SPDX-License-Identifier: AGPL-3.0-or-later
"""Certificate sign-in with certificates this server issued itself.

x509_provider is this server's CA and x509_consumer signs its certificates
in, keyed by default on the certificate's CN. The CA used to write the
username there (else the email). A user can change their username and
another user can then take it, so the second holder's certificate carried
the first holder's CN and signed in to the first holder's account.

Now the CA's CN is the user id, and a certificate the server issued signs
in only as the account it was issued to, whatever its names say.
"""

import os
import uuid
from typing import Any, Callable, Dict, Iterator, List
from urllib.parse import quote

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.x509_consumer.BLL_X509Consumer import (
    UserX509LinkManager,
    X509TrustAnchorManager,
)
from zephyrex.extensions.x509_consumer.EXT_X509Consumer import EXT_X509Consumer
from zephyrex.extensions.x509_provider.EXT_X509Provider import EXT_X509Provider
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.testing.factories import create_user

LOGIN = "/v1/auth/x509/login"
ISSUE = "/v1/x509_provider/certificate/issue"
HEADER = "X-SSL-Client-Cert"
PROXY = "10.20.30.40"
PROXY_NETWORK = "10.20.30.0/24"


def _csr() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "any")]))
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )


def _common_name(certificate_pem: str) -> str:
    leaf = x509.load_pem_x509_certificate(certificate_pem.encode())
    return str(leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)


class TestCertificatesThisServerIssued(ExtensionServerMixin):
    extension_class = EXT_X509Consumer

    @pytest.fixture(scope="module")
    def server(self, request):
        """The consumer and the provider in one server: the CA's
        certificates signed in here."""
        from conftest import CORE_COMPANION_EXTENSIONS

        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
        from zephyrex.testing.apps import build_for

        prepare_test_registry()
        names: List[str] = []
        for extension in (EXT_X509Consumer, EXT_X509Provider):
            for name in [extension.name] + [d.name for d in extension.dependencies.ext]:
                if name not in names:
                    names.append(name)
        names += [c for c in CORE_COMPANION_EXTENSIONS if c not in names]
        worker = os.environ.get("PYTEST_XDIST_WORKER", "")
        app = build_for(
            request,
            db_prefix=f"test.x509_own_ca.{worker}" if worker else "test.x509_own_ca",
            extensions=",".join(names),
        )
        return TestClient(app)

    @pytest.fixture(scope="module")
    def authority(self, server) -> Dict[str, Any]:
        response = server.post(
            "/v1/x509_provider/ca/generate",
            json={"name": "own-ca", "common_name": "Own Client CA"},
            headers={"X-API-Key": env("ROOT_API_KEY")},
        )
        assert response.status_code == 200, response.text
        return dict(response.json())

    @pytest.fixture
    def anchor(self, server, authority) -> Iterator[Any]:
        """The CA as a trust anchor, keyed on the CN (the default)."""
        manager = X509TrustAnchorManager(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        )
        row = manager.create(
            name=f"own-{uuid.uuid4().hex[:8]}",
            ca_cert_pem=authority["certificate_pem"],
            revocation_check="none",
        )
        yield row
        manager.delete(id=str(row.id))

    @pytest.fixture
    def proxied(self, server, set_env: Callable[[str, str], None]) -> TestClient:
        set_env("X509_CONSUMER_TRUSTED_PROXIES", PROXY_NETWORK)
        set_env("X509_PROVIDER_MAX_ISSUANCES_PER_DAY", "1000")
        set_env("REGISTRATION_MODE", "open")
        return TestClient(server.app, client=(PROXY, 44321))

    @staticmethod
    def issue(server, user) -> str:
        response = server.post(
            ISSUE,
            json={"csr_pem": _csr()},
            headers={"Authorization": f"Bearer {user.jwt}"},
        )
        assert response.status_code == 200, response.text
        return str(response.json()["certificate"]["certificate_pem"])

    @staticmethod
    def login(client: TestClient, certificate_pem: str) -> Any:
        return client.post(LOGIN, json={}, headers={HEADER: quote(certificate_pem)})

    @staticmethod
    def rename(server, user_id: str, username: str) -> None:
        registry = server.app.state.model_registry
        UserModel.DB(registry.DB.manager.Base).update(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            id=user_id,
            new_properties={"username": username},
        )

    def test_a_username_another_user_takes_does_not_reach_its_first_account(
        self, server, proxied, anchor
    ):
        alice, bob = create_user(server), create_user(server)
        name = f"alice-{uuid.uuid4().hex[:8]}"
        self.rename(server, alice.id, name)
        first = self.login(proxied, self.issue(server, alice))
        assert first.status_code == 200, first.text
        assert first.json()["user_id"] == alice.id
        # Alice moves on; Bob takes her old username and gets a certificate.
        self.rename(server, alice.id, f"{name}-moved")
        self.rename(server, bob.id, name)
        bobs = self.issue(server, bob)
        assert _common_name(bobs) == bob.id
        second = self.login(proxied, bobs)
        assert second.status_code == 200, second.text
        assert second.json()["user_id"] == bob.id

    def test_a_link_to_another_account_refuses_the_certificate(
        self, server, proxied, anchor
    ):
        alice, bob = create_user(server), create_user(server)
        bobs = self.issue(server, bob)
        # Whatever links the certificate's name to Alice (a name Bob took
        # over before this fix, or a ROOT mistake), Bob's certificate is his.
        UserX509LinkManager(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        ).create(
            user_id=alice.id,
            trust_anchor_id=str(anchor.id),
            identity=_common_name(bobs),
        )
        response = self.login(proxied, bobs)
        assert response.status_code == 403, response.text

    def test_a_renewed_certificate_reaches_its_owner_without_a_new_account(
        self, server, proxied, anchor, set_env
    ):
        # Registration closed: an unknown identity would be refused. A
        # certificate this server issued links to its owner on first use,
        # so a renewal under the new CN needs no re-linking.
        set_env("REGISTRATION_MODE", "closed")
        carol = create_user(server)
        response = self.login(proxied, self.issue(server, carol))
        assert response.status_code == 200, response.text
        assert response.json()["user_id"] == carol.id

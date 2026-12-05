# SPDX-License-Identifier: AGPL-3.0-or-later
"""An app can be both a SAML service provider and a SAML identity provider.

Both extensions once named a routed manager ``SamlIdentityProviderManager``;
routers are keyed by manager class name, so in an app loading both, the
IdP's endpoints replaced the SP's: no IdP administration, no sign-in, no
assertion consumer service.
"""

import os
from typing import List, Set

import pytest

from fastapi.routing import iter_route_contexts
from zephyrex.extensions.saml_consumer.BLL_SAMLConsumer import ROUTE_PREFIX
from zephyrex.extensions.saml_consumer.EXT_SAMLConsumer import EXT_SAMLConsumer
from zephyrex.extensions.saml_provider.BLL_SAMLProvider import METADATA_PATH, PREFIX
from zephyrex.extensions.saml_provider.EXT_SAMLProvider import EXT_SAMLProvider


@pytest.fixture(scope="module")
def paths(request) -> Set[str]:
    from conftest import CORE_COMPANION_EXTENSIONS

    from zephyrex.testing.apps import build_for
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    prepare_test_registry()
    names: List[str] = []
    for extension in (EXT_SAMLConsumer, EXT_SAMLProvider):
        for name in [extension.name] + [d.name for d in extension.dependencies.ext]:
            if name not in names:
                names.append(name)
    names += [c for c in CORE_COMPANION_EXTENSIONS if c not in names]
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    app = build_for(
        request, db_prefix=f"test.saml_both.{worker}", extensions=",".join(names)
    )
    # Routers sit in nested mounts: walk them, not the top level alone.
    return {
        getattr(context.route, "path", "")
        for context in iter_route_contexts(app.routes)
    }


def test_the_service_provider_keeps_its_routes(paths: Set[str]) -> None:
    for path in (
        f"{ROUTE_PREFIX}/import",
        f"{ROUTE_PREFIX}/{{idp_id}}/login",
        f"{ROUTE_PREFIX}/{{idp_id}}/metadata",
    ):
        assert path in paths, path


def test_the_identity_provider_keeps_its_routes(paths: Set[str]) -> None:
    assert f"{PREFIX}{METADATA_PATH}" in paths

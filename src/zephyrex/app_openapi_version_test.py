# SPDX-License-Identifier: AGPL-3.0-or-later
"""The app serves OpenAPI 3.1.0 and says so (2026-12-08).

FastAPI 0.16x stopped taking ``openapi_version`` as a constructor keyword
(it is an attribute only); ``build_app`` passed it, so every app build raised
``TypeError`` on the new lock. The version is now set on the built app, so it
stays pinned if FastAPI's default moves."""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from zephyrex.testing.apps import built_app


def _prefix() -> str:
    return f"openapi_version_{uuid.uuid4().hex[:8]}"


def test_the_app_declares_openapi_3_1_0():
    with built_app(db_prefix=_prefix()) as app:
        assert app.openapi_version == "3.1.0"
        assert app.openapi()["openapi"] == "3.1.0"


def test_the_served_document_says_3_1_0():
    with built_app(db_prefix=_prefix()) as app:
        with TestClient(app) as client:
            response = client.get("/openapi.json")
        assert response.status_code == 200
        assert response.json()["openapi"] == "3.1.0"
        # Negative control: the document is the app's own, not a stub.
        assert response.json()["paths"], "the document lists the app's routes"

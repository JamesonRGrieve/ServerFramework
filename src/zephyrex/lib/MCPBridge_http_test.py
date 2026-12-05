# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MCP endpoint over HTTP, end to end (2026-12-04).

The bridge copied the mcp app's routes but not its lifespan, so the session
manager never ran and every request to /mcp failed; mcp's default transport
security allowed loopback alone, so a deployed host was refused; and the
stateful default kept a session table any anonymous client could fill
(GHSA-84m7-p3x7-pcfv). Now: stateless, run in the app's lifespan, and the
hosts this server answers as allowed (others still refused)."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterator, Optional

import pytest

PROTOCOL = "2025-06-18"
HOST = "api.example.com"
ALLOWED = "app.example.com"


@pytest.fixture(scope="module")
def mcp_app(request, tmp_path_factory) -> Iterator[Any]:
    from zephyrex.testing.apps import build_for
    from zephyrex.lib.Environment import refresh_settings
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    tmp = tmp_path_factory.mktemp("mcp_http")
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_NAME", f"mcp_http_{os.getpid()}")
        patch.setenv("DATABASE_PATH", str(tmp))
        patch.setenv("MCP", "true")
        patch.setenv("SERVER_URI", f"https://{HOST}")
        patch.setenv("ALLOWED_DOMAINS", ALLOWED)
        patch.setenv("APP_CORS_ALLOWED_ORIGINS", f"https://{ALLOWED}")
        refresh_settings()
        prepare_test_registry()
        app = build_for(
            request, extensions="", db_prefix=f"mcp.http.{worker}.{os.getpid()}"
        )
    refresh_settings()
    yield app


def _endpoint(app: Any) -> Any:
    route = next(r for r in app.routes if getattr(r, "path", None) == "/mcp")
    return route.app


def _rpc(
    client: Any,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    host: str = HOST,
    origin: Optional[str] = None,
    raw: bool = False,
) -> Any:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": host,
        "MCP-Protocol-Version": PROTOCOL,
    }
    if origin:
        headers["Origin"] = origin
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    response = client.post("/mcp", headers=headers, content=json.dumps(body))
    if raw:
        return response
    assert response.status_code == 200, (response.status_code, response.text)
    return _message(response)


def _message(response: Any) -> Dict[str, Any]:
    """The JSON-RPC message of a JSON or a server-sent-events response."""
    if response.headers.get("content-type", "").startswith("application/json"):
        message: Dict[str, Any] = response.json()
        return message
    for line in response.text.splitlines():
        if line.startswith("data:"):
            parsed: Dict[str, Any] = json.loads(line[len("data:") :].strip())
            return parsed
    raise AssertionError(f"no message in {response.text!r}")


INITIALIZE = {
    "protocolVersion": PROTOCOL,
    "capabilities": {},
    "clientInfo": {"name": "framework-test", "version": "1"},
}


@pytest.fixture
def client(mcp_app) -> Iterator[Any]:
    from starlette.testclient import TestClient

    with TestClient(mcp_app, base_url=f"https://{HOST}") as test_client:
        yield test_client


def test_initialize_over_http(client):
    message = _rpc(client, "initialize", INITIALIZE)
    assert message["result"]["serverInfo"]["name"]
    assert message["result"]["protocolVersion"] == PROTOCOL


def test_tools_list_and_call_over_http(client):
    _rpc(client, "initialize", INITIALIZE)
    tools = _rpc(client, "tools/list")["result"]["tools"]
    assert tools, "the bridge listed no tools"
    result = _rpc(client, "tools/call", {"name": "no_such_tool", "arguments": {}})
    assert result["result"]["isError"] is True


def test_stateless_keeps_no_sessions(client, mcp_app):
    for _ in range(5):
        response = _rpc(client, "initialize", INITIALIZE, raw=True)
        assert response.status_code == 200
        assert "mcp-session-id" not in response.headers
    manager = _endpoint(mcp_app).session_manager
    assert manager.stateless is True
    assert len(manager._server_instances) == 0


def test_the_app_can_start_again(mcp_app):
    """A session manager runs once; each lifespan gets its own."""
    from starlette.testclient import TestClient

    for _ in range(2):
        with TestClient(mcp_app, base_url=f"https://{HOST}") as test_client:
            assert _rpc(test_client, "initialize", INITIALIZE)["result"]


@pytest.mark.parametrize(
    "host", [ALLOWED, f"{HOST}:443", "localhost:1996", "127.0.0.1"]
)
def test_the_servers_own_hosts_are_allowed(client, host):
    assert _rpc(client, "initialize", INITIALIZE, host=host)["result"]


@pytest.mark.parametrize(
    "host", ["evil.example.net", "api.example.com.evil.net", "example.com"]
)
def test_other_hosts_are_still_refused(client, host):
    response = _rpc(client, "initialize", INITIALIZE, host=host, raw=True)
    assert response.status_code == 421


@pytest.mark.parametrize("origin", ["https://evil.example.net", f"http://{HOST}"])
def test_other_origins_are_refused(client, origin):
    response = _rpc(client, "initialize", INITIALIZE, origin=origin, raw=True)
    assert response.status_code == 403


def test_a_same_origin_request_is_allowed(client):
    """Cross-origin POSTs are refused before MCP by the framework's own
    cross-site check; the transport's origin allowlist is pinned in
    TestTransportSecurity."""
    assert _rpc(client, "initialize", INITIALIZE, origin=f"https://{HOST}")["result"]


class TestTransportSecurity:
    def _settings(self, **environ: str) -> Any:
        from zephyrex.lib.MCPBridge import transport_security

        return transport_security(environ)

    def test_protection_is_on(self):
        assert self._settings(
            SERVER_URI="https://a.example"
        ).enable_dns_rebinding_protection

    def test_hosts_from_server_uri_and_allowed_domains(self):
        s = self._settings(
            SERVER_URI="https://api.example.com:8443/base",
            ALLOWED_DOMAINS="app.example.com, https://admin.example.com",
        )
        for host in (
            "api.example.com:8443",
            "api.example.com",
            "api.example.com:*",
            "app.example.com",
            "admin.example.com",
            "localhost:*",
        ):
            assert host in s.allowed_hosts
        assert "evil.example.net" not in s.allowed_hosts

    def test_a_wildcard_domain_list_turns_the_check_off(self):
        assert not self._settings(ALLOWED_DOMAINS="*").enable_dns_rebinding_protection

    def test_origins_allowed(self):
        s = self._settings(
            SERVER_URI="https://api.example.com",
            ALLOWED_DOMAINS="app.example.com",
            APP_CORS_ALLOWED_ORIGINS="https://web.example.com",
        )
        for origin in (
            "https://api.example.com",
            "https://app.example.com",
            "https://web.example.com",
            "http://localhost:*",
        ):
            assert origin in s.allowed_origins
        assert "http://api.example.com" not in s.allowed_origins
        assert "https://evil.example.net" not in s.allowed_origins

    def test_a_wildcard_cors_origin_is_not_copied(self):
        s = self._settings(APP_CORS_ALLOWED_ORIGINS="*, https://x.example/")
        assert "*" not in s.allowed_origins
        assert "https://x.example" in s.allowed_origins


class TestPathParameters:
    """A path parameter fills one segment: a tool argument cannot reach
    another route (``../admin``) or add a query (``x?y=z``)."""

    @pytest.fixture
    def bridge(self):
        from fastapi import FastAPI

        from zephyrex.lib.MCPBridge import _build_tools_from_openapi

        app = FastAPI()

        @app.get("/items/{item_id}", operation_id="get_item")
        async def get_item(item_id: str) -> Dict[str, Any]:
            return {"route": "item", "item_id": item_id}

        @app.get("/admin/secret", operation_id="admin_secret")
        async def admin_secret() -> Dict[str, Any]:
            return {"route": "admin"}

        @app.get("/items/{item_id}/admin/secret", operation_id="nested")
        async def nested(item_id: str) -> Dict[str, Any]:
            return {"route": "nested"}

        return app, _build_tools_from_openapi(app.openapi())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["..%2Fadmin%2Fsecret", "x?y=z", "x#frag", "a b"])
    async def test_a_value_stays_in_its_segment(self, bridge, value):
        from zephyrex.lib.MCPBridge import _call_tool_via_app

        app, tools = bridge
        result = await _call_tool_via_app(
            app,
            "get_item",
            {"param_item_id": value},
            tools,
            {"accept": "application/json"},
        )
        payload = json.loads(result.content[0].text)
        assert payload == {"route": "item", "item_id": value}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value", ["../admin/secret", "x/admin/secret", "..", ".", "a\\b", ""]
    )
    async def test_a_value_that_is_not_one_segment_is_refused(self, bridge, value):
        from zephyrex.lib.MCPBridge import _call_tool_via_app

        app, tools = bridge
        result = await _call_tool_via_app(
            app,
            "get_item",
            {"param_item_id": value},
            tools,
            {"accept": "application/json"},
        )
        assert result.is_error is True
        assert "route" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_a_plain_value_still_works(self, bridge):
        from zephyrex.lib.MCPBridge import _call_tool_via_app

        app, tools = bridge
        result = await _call_tool_via_app(
            app,
            "get_item",
            {"param_item_id": "abc-123"},
            tools,
            {"accept": "application/json"},
        )
        assert json.loads(result.content[0].text) == {
            "route": "item",
            "item_id": "abc-123",
        }

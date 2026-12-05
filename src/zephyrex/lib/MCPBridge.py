# SPDX-License-Identifier: AGPL-3.0-or-later
"""MCP 2.0 bridge — exposes every FastAPI route as an MCP tool.

Replaces fastapi-mcp (incompatible with mcp>=2.0) with a direct bridge
that introspects the OpenAPI schema and proxies tool calls through
the internal ASGI transport. Supports TOON content negotiation via the
Accept header forwarded from the MCP request.
"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Mapping
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import (
    StreamableHTTPASGIApp,
    StreamableHTTPSessionManager,
)
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from zephyrex.lib.Logging import logger


def _operation_id_to_tool_name(op_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", op_id)[:64]


def _build_tools_from_openapi(schema: dict) -> list[types.Tool]:
    tools = []
    paths = schema.get("paths", {})
    for path, methods in paths.items():
        for method, spec in methods.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            op_id = spec.get("operationId")
            if not op_id:
                continue
            summary = spec.get("summary") or f"{method.upper()} {path}"
            desc_parts = [summary]
            if spec.get("description") and spec["description"] != summary:
                desc_parts.append(spec["description"])
            desc_parts.append(f"Endpoint: {method.upper()} {path}")
            desc_parts.append("Requires: Authorization: Bearer <JWT>")
            description = "\n".join(desc_parts)

            input_props: dict[str, Any] = {
                "method": {
                    "type": "string",
                    "const": method.upper(),
                    "description": "HTTP method",
                },
                "path": {"type": "string", "const": path, "description": "API path"},
            }
            required = ["method", "path"]

            params = spec.get("parameters", [])
            for param in params:
                pname = param.get("name", "")
                pschema = param.get("schema", {"type": "string"})
                pschema["description"] = param.get("description", f"Parameter: {pname}")
                input_props[f"param_{pname}"] = pschema
                if param.get("required"):
                    required.append(f"param_{pname}")

            body = spec.get("requestBody", {})
            if body:
                body_content = body.get("content", {})
                json_schema = body_content.get("application/json", {}).get(
                    "schema", {"type": "object"}
                )
                input_props["body"] = json_schema

            tools.append(
                types.Tool(
                    name=_operation_id_to_tool_name(op_id),
                    description=description[:1024],
                    input_schema={
                        "type": "object",
                        "properties": input_props,
                        "required": required,
                    },
                )
            )
    return tools


def _is_path_segment(value: str) -> bool:
    """Whether ``value`` can stand as one path segment: no separator and no
    dot segment."""
    return (
        bool(value) and value not in (".", "..") and not any(c in value for c in "/\\")
    )


async def _call_tool_via_app(
    app: FastAPI,
    name: str,
    arguments: dict[str, Any] | None,
    tools: list[types.Tool],
    forwarded_headers: dict[str, str],
) -> types.CallToolResult:
    tool = next((t for t in tools if t.name == name), None)
    if not tool:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Unknown tool: {name}")],
            is_error=True,
        )

    props = tool.input_schema.get("properties", {})
    method = props.get("method", {}).get("const", "GET")
    path = props.get("path", {}).get("const", "/")

    args = arguments or {}
    body = args.get("body")
    query_params = {}
    path_params = {}

    for key, val in args.items():
        if key.startswith("param_"):
            param_name = key[6:]
            if f"{{{param_name}}}" in path:
                path_params[param_name] = str(val)
            else:
                query_params[param_name] = str(val)

    # Each value fills one path segment, so "../admin" or "x?y=z" cannot turn
    # one tool's call into another route's. Quoting alone can't hold a slash:
    # the app routes on the decoded path, where %2F is a separator again.
    for pname, pval in path_params.items():
        if not _is_path_segment(pval):
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=f"Invalid value for path parameter {pname}"
                    )
                ],
                is_error=True,
            )
        path = path.replace(f"{{{pname}}}", quote(pval, safe=""))

    headers = {**forwarded_headers}
    if "accept" not in {k.lower() for k in headers}:
        headers["Accept"] = "application/toon"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://mcp-internal",
    ) as client:
        response = await client.request(
            method=method,
            url=path,
            params=query_params or None,
            json=body if body else None,
            headers=headers,
        )

    content_type = response.headers.get("content-type", "")
    text = response.text

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        is_error=response.status_code >= 400,
    )


def mount_mcp(app: FastAPI, *, name: str, mount_path: str = "/mcp") -> Server:
    """Build an MCP 2.0 server from *app*'s OpenAPI schema and mount it."""

    schema = app.openapi()
    tools = _build_tools_from_openapi(schema)
    logger.info(
        "MCP bridge: %d tools from %d OpenAPI paths",
        len(tools),
        len(schema.get("paths", {})),
    )

    async def on_list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx, params):
        forwarded = {}
        http_request = getattr(ctx, "request", None)
        if http_request is not None:
            req_headers = getattr(http_request, "headers", {})
            for hdr in ("authorization", "accept", "x-api-key"):
                val = req_headers.get(hdr)
                if val:
                    forwarded[hdr] = val
        return await _call_tool_via_app(
            app, params.name, params.arguments, tools, forwarded
        )

    server = Server(
        name,
        description=f"{name} MCP Server — REST/GQL bridge with TOON support",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )

    # Stateless: the bridge keeps nothing per session (its tools are fixed and
    # each call forwards that request's own credentials), so there is no
    # session table for anonymous clients to fill (GHSA-84m7-p3x7-pcfv).
    manager_options: Dict[str, Any] = {
        "app": server,
        "stateless": True,
        "security_settings": transport_security(),
    }
    endpoint = StreamableHTTPASGIApp(StreamableHTTPSessionManager(**manager_options))
    app.router.routes.append(Route(mount_path, endpoint=endpoint))

    # The session manager serves requests only inside its run(), which the
    # mcp app runs in its own lifespan; mounted into this app, it runs in this
    # app's. A manager runs once, so each lifespan gets a fresh one.
    app_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(target: Any) -> AsyncIterator[Any]:
        endpoint.session_manager = StreamableHTTPSessionManager(**manager_options)
        async with endpoint.session_manager.run():
            async with app_lifespan(target) as state:
                yield state

    app.router.lifespan_context = lifespan
    return server


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")


def _host_of(entry: str) -> str:
    """The host (with any port) an ``ALLOWED_DOMAINS``/``SERVER_URI`` entry
    names, whether written as a URL or a bare name."""
    entry = entry.strip()
    if not entry:
        return ""
    parsed = urlparse(entry if "://" in entry else f"//{entry}")
    return (parsed.netloc or "").lower()


def transport_security(
    environ: Mapping[str, str] | None = None,
) -> TransportSecuritySettings:
    """DNS-rebinding protection for the MCP endpoint, allowing the hosts this
    server answers as: ``SERVER_URI``'s, each of ``ALLOWED_DOMAINS`` and
    loopback, on any port. Origins: ``APP_CORS_ALLOWED_ORIGINS``, https on
    those hosts, and loopback. mcp's own default allows loopback alone, so
    every deployed request was refused. ``ALLOWED_DOMAINS=*`` (development
    only: production refuses it) turns the check off."""
    from zephyrex.lib.Environment import env

    def read(name: str) -> str:
        return (environ.get(name, "") if environ is not None else env(name)) or ""

    domains = [d.strip() for d in read("ALLOWED_DOMAINS").split(",") if d.strip()]
    if "*" in domains:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    hosts: List[str] = []
    for entry in [read("SERVER_URI"), *domains]:
        host = _host_of(entry)
        if host and host not in hosts:
            hosts.append(host)
    allowed_hosts: List[str] = []
    allowed_origins: List[str] = []
    for host in hosts:
        bare = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        allowed_hosts += [host, bare, f"{bare}:*"]
        allowed_origins += [f"https://{host}", f"https://{bare}", f"https://{bare}:*"]
    for host in LOOPBACK_HOSTS:
        allowed_hosts += [host, f"{host}:*"]
        allowed_origins += [f"http://{host}", f"http://{host}:*"]
    allowed_origins += [
        o.strip().rstrip("/")
        for o in read("APP_CORS_ALLOWED_ORIGINS").split(",")
        if o.strip() and o.strip() != "*"
    ]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(allowed_hosts)),
        allowed_origins=list(dict.fromkeys(allowed_origins)),
    )

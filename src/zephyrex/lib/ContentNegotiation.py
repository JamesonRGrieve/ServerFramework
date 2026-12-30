# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Multi-format content negotiation for REST and MCP endpoints.

Supports five serialization formats via Content-Type (request parsing) and
Accept (response serialization) headers, plus format-suffix URL routing:

1. TOON  (application/toon)  -- compact, token-efficient LLM format
2. JSON  (application/json)  -- default, backward-compatible
3. YAML  (application/yaml, application/x-yaml)
4. TOML  (application/toml)
5. XML   (application/xml, text/xml)

Usage::

    from zephyrex.lib.ContentNegotiation import ContentNegotiationMiddleware

    app.add_middleware(ContentNegotiationMiddleware)

Clients request a format in three (prioritized) ways:

1. URL suffix -- ``/items.toon``, ``/items.yaml``, etc.
2. ``Accept`` header -- standard HTTP content negotiation.
3. Default -- ``application/json`` when neither is present.

A route with a file field also takes ``multipart/form-data`` (``FileFields``).

``case=`` on the ``Accept`` entry asks for the response's field names in
another case, in any format: ``application/json; case=camel`` (``snake``, the
default, ``camel``, ``pascal``, ``kebab`` or ``scream``; see ``FieldCase``).
"""

from __future__ import annotations

import json
import re
import tomllib
from typing import Any
from urllib.parse import parse_qsl
from xml.etree.ElementTree import Element, indent, tostring

import anyio
import tomli_w
import yaml
from defusedxml.ElementTree import fromstring as xml_fromstring
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from toon_format import decode as toon_decode
from toon_format import encode as toon_encode
from zephyrex.lib.FieldCase import CASES, DEFAULT_CASE, renamed
from zephyrex.lib.FileFields import (
    FILE_ROUTE_ATTRIBUTE,
    MIME_MULTIPART,
    FileRoute,
    multipart_as_json,
)
from zephyrex.lib.InboundSecurity import (
    configured_max_body_bytes,
    request_body_cap,
    send_body_too_large,
)
from zephyrex.lib.RequestBody import route_mark
from zephyrex.lib.RoutePath import route_path

# ---------------------------------------------------------------------------
# Media-type constants
# ---------------------------------------------------------------------------

MIME_JSON = "application/json"
MIME_TOON = "application/toon"
MIME_YAML = "application/yaml"
MIME_YAML_ALT = "application/x-yaml"
MIME_TOML = "application/toml"
MIME_XML = "application/xml"
MIME_XML_ALT = "text/xml"
# Accepted on requests only (HTML forms, OAuth token requests, SAML's
# HTTP-POST binding); never offered as a response format.
MIME_FORM = "application/x-www-form-urlencoded"

# Map every recognized media type to its canonical key.
_MEDIA_TYPE_MAP: dict[str, str] = {
    MIME_JSON: "json",
    MIME_TOON: "toon",
    MIME_YAML: "yaml",
    MIME_YAML_ALT: "yaml",
    MIME_TOML: "toml",
    MIME_XML: "xml",
    MIME_XML_ALT: "xml",
}

# URL suffix -> canonical key.
_SUFFIX_MAP: dict[str, str] = {
    ".json": "json",
    ".toon": "toon",
    ".yaml": "yaml",
    ".toml": "toml",
    ".xml": "xml",
}

# Canonical key -> primary media type for response Content-Type.
_KEY_TO_MIME: dict[str, str] = {
    "json": MIME_JSON,
    "toon": MIME_TOON,
    "yaml": MIME_YAML,
    "toml": MIME_TOML,
    "xml": MIME_XML,
}

DEFAULT_FORMAT = "json"

# Paths whose requests and responses pass through untouched: a forward-auth
# verifier answers a proxy's subrequest whatever the page's Accept said, and
# a reverse proxy relays bodies and media types it does not own.
_PASS_THROUGH_PATHS: list[re.Pattern[str]] = []


def skip_negotiation(path_pattern: str) -> None:
    """Leave requests to paths matching ``path_pattern`` (a regular
    expression matched against the whole path) out of content negotiation:
    no suffix rewrite, no transcoding, no 406 or 415."""
    _PASS_THROUGH_PATHS.append(re.compile(path_pattern))


# A browser's EventSource sends ``Accept: text/event-stream``. The route answers with
# the stream or a JSON refusal itself; negotiating it would refuse every stream (406).
EVENT_STREAM = "text/event-stream"


def _is_the_openapi_document(scope: Scope) -> bool:
    """Whether the request is for the app's own OpenAPI document. Its path
    ends in ``.json``, and the suffix rewrite turned ``/openapi.json`` into
    ``/openapi``, which no route serves: the document answered 404 in every
    environment, EXPOSE_DOCS or not."""
    openapi_url = getattr(scope.get("app"), "openapi_url", None)
    return bool(openapi_url) and route_path(scope) == openapi_url


def asks_for_a_stream(scope: Scope) -> bool:
    """Whether the request is a GET that accepts server-sent events."""
    if scope.get("method", "GET") != "GET":
        return False
    for key, value in scope.get("headers", []):
        if key.lower() == b"accept":
            accepted = value.decode("latin-1").lower().split(",")
            return any(part.split(";")[0].strip() == EVENT_STREAM for part in accepted)
    return False


# Paths that take form-encoded bodies. Elsewhere a form body is refused: an
# HTML form is the one body another site's page can send without a CORS
# preflight, so routes that never expect one never read one.
_FORM_PATHS: list[re.Pattern[str]] = []


def accept_form_bodies(path_pattern: str) -> None:
    """Let requests to paths matching ``path_pattern`` (a regular expression
    matched against the whole path) send application/x-www-form-urlencoded
    bodies, read as one string per field."""
    _FORM_PATHS.append(re.compile(path_pattern))


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def serialize(data: Any, fmt: str) -> tuple[str, str]:
    """Serialize *data* to the format identified by canonical key *fmt*.

    Returns ``(body_text, content_type)``.

    Raises ``ValueError`` for unsupported formats.
    """
    if fmt == "json":
        return json.dumps(data, default=str), MIME_JSON
    if fmt == "toon":
        return toon_encode(data), MIME_TOON
    if fmt == "yaml":
        return (
            yaml.safe_dump(data, default_flow_style=False, allow_unicode=True),
            MIME_YAML,
        )
    if fmt == "toml":
        # TOML requires a top-level table; wrap bare values.
        if not isinstance(data, dict):
            data = {"value": data}
        return tomli_w.dumps(data), MIME_TOML
    if fmt == "xml":
        return _dict_to_xml(data), MIME_XML
    raise ValueError(f"Unsupported serialization format: {fmt}")


def deserialize(body: str | bytes, fmt: str) -> Any:
    """Deserialize *body* from the format identified by canonical key *fmt*.

    Returns the parsed Python object (dict / list / scalar).

    Raises ``ValueError`` for unsupported formats or malformed input.
    """
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    if not body.strip():
        raise ValueError("Empty request body")
    if fmt == "json":
        return json.loads(body)
    if fmt == "toon":
        return toon_decode(body)
    if fmt == "yaml":
        return yaml.load(body, Loader=_NoAliasLoader)  # noqa: S506 (safe, no aliases)
    if fmt == "toml":
        return tomllib.loads(body)
    if fmt == "xml":
        return _xml_to_dict(body)
    if fmt == "form":
        return _form_to_dict(body)
    raise ValueError(f"Unsupported deserialization format: {fmt}")


class _NoAliasLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that refuses anchors' aliases (and so merge keys).

    An alias is a reference, so a few hundred bytes of nested aliases parse
    to a small graph that expands exponentially once re-encoded as JSON. A
    request body has no use for them."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.composer.ComposerError(
                None,
                None,
                "YAML aliases are not accepted",
                self.peek_event().start_mark,
            )
        return super().compose_node(parent, index)


def _form_to_dict(body: str) -> dict[str, str]:
    """A form body as one string per field. A field given twice is refused
    (RFC 6749 §3.2): which value a reader takes would be ambiguous."""
    fields: dict[str, str] = {}
    for name, value in parse_qsl(body, keep_blank_values=True, strict_parsing=True):
        if name in fields:
            raise ValueError(f"Form field {name!r} given more than once")
        fields[name] = value
    return fields


# ---------------------------------------------------------------------------
# XML helpers (simple recursive dict <-> XML)
# ---------------------------------------------------------------------------

_XML_ROOT_TAG = "root"
_XML_ITEM_TAG = "item"


def _dict_to_xml(data: Any, root_tag: str = _XML_ROOT_TAG) -> str:
    """Convert a Python dict/list/scalar to a simple XML string."""
    root = _build_element(root_tag, data)
    indent(root)
    return tostring(root, encoding="unicode", xml_declaration=True)


# Characters that are illegal in XML 1.0. ElementTree does not reject them
# — it writes them raw, producing output that then fails to re-parse ("not
# well-formed"). Strip them so serialized XML is always well-formed regardless
# of the underlying data (e.g. a record field holding a control character).
# Valid: #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF].
def _xml_safe(text: str) -> str:
    """Remove XML-1.0-illegal characters so the result always re-parses."""
    return "".join(
        ch
        for ch in text
        if (o := ord(ch)) in (0x09, 0x0A, 0x0D)
        or 0x20 <= o <= 0xD7FF
        or 0xE000 <= o <= 0xFFFD
        or 0x10000 <= o <= 0x10FFFF
    )


def _build_element(tag: str, value: Any) -> Element:
    """Recursively build an ``Element`` tree from *value*."""
    elem = Element(tag)
    if isinstance(value, dict):
        for k, v in value.items():
            child = _build_element(str(k), v)
            elem.append(child)
    elif isinstance(value, (list, tuple)):
        for item in value:
            child = _build_element(_XML_ITEM_TAG, item)
            elem.append(child)
    elif value is None:
        elem.text = ""
    elif isinstance(value, bool):
        elem.text = "true" if value else "false"
    else:
        elem.text = _xml_safe(str(value))
    return elem


def _xml_to_dict(xml_str: str) -> Any:
    """Parse a simple XML string back to a Python dict/list/scalar."""
    root = xml_fromstring(xml_str)
    return _parse_element(root)


def _parse_element(elem: Element) -> Any:
    """Recursively parse an ``Element`` into a Python object."""
    children = list(elem)
    if not children:
        # Leaf node -- coerce text to Python types.
        return _coerce_text(elem.text)

    # If all children share the same tag and that tag is the item sentinel,
    # produce a list.
    if all(c.tag == _XML_ITEM_TAG for c in children):
        return [_parse_element(c) for c in children]

    # Otherwise produce a dict.
    result: dict[str, Any] = {}
    for child in children:
        result[child.tag] = _parse_element(child)
    return result


def _coerce_text(text: str | None) -> Any:
    """Best-effort coercion of XML text to native Python types."""
    if text is None or text == "":
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


# ---------------------------------------------------------------------------
# Content-negotiation resolution
# ---------------------------------------------------------------------------


def _is_json_suffix(media_type: str) -> bool:
    """A JSON-based media type by its structured-syntax suffix (RFC 6839),
    such as application/scim+json: read and written as JSON."""
    return media_type.endswith("+json")


def resolve_request_format(content_type: str | None) -> str | None:
    """Return the canonical format key for the given ``Content-Type`` header.

    Returns ``"json"`` when the header is absent. Returns ``None`` when the
    content type is explicitly set to an unsupported format (→ caller
    should return 415).
    """
    if not content_type:
        return DEFAULT_FORMAT
    media_type = content_type.split(";")[0].strip().lower()
    if not media_type or media_type in ("application/json", "text/json"):
        return DEFAULT_FORMAT
    if _is_json_suffix(media_type):
        return DEFAULT_FORMAT
    if media_type == MIME_FORM:
        return "form"
    return _MEDIA_TYPE_MAP.get(media_type)


def resolve_response_format(
    accept: str | None,
    path: str | None = None,
) -> str | None:
    """Determine the best response format from the ``Accept`` header and URL
    suffix.

    URL suffix takes precedence over the ``Accept`` header.

    Returns ``None`` when the client explicitly requests a format that is
    not supported (→ caller should return 406).
    """
    # 1. URL suffix wins.
    if path:
        for suffix, key in _SUFFIX_MAP.items():
            if path.endswith(suffix):
                return key

    # 2. Accept header.
    return _accepted(accept)[0]


def resolve_field_case(accept: str | None) -> str | None:
    """The case the ``Accept`` header's chosen entry asks field names in
    (``application/json; case=camel``; see ``FieldCase``), or None for one
    there is not (→ caller should return 406)."""
    case = _accepted(accept)[1]
    return case if case in CASES else None


def _accepted(accept: str | None) -> tuple[str | None, str]:
    """The format and field case of the ``Accept`` entry with the highest
    quality; no format when none is offered."""
    if not accept or accept == "*/*":
        return DEFAULT_FORMAT, DEFAULT_CASE

    best_key: str | None = None
    best_case = DEFAULT_CASE
    best_q: float = -1.0
    for entry in accept.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(";")
        media = parts[0].strip().lower()
        q = 1.0
        case = DEFAULT_CASE
        for param in parts[1:]:
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
            elif param.lower().startswith("case="):
                case = param[len("case=") :].strip(' "').lower()
        if media == "*/*":
            offered: str | None = DEFAULT_FORMAT
        elif _is_json_suffix(media):
            # Another standard's document (SCIM, say): its names are its own.
            offered, case = DEFAULT_FORMAT, DEFAULT_CASE
        else:
            offered = _MEDIA_TYPE_MAP.get(media)
        if offered is not None and q > best_q:
            best_q, best_key, best_case = q, offered, case

    return best_key, best_case


def strip_format_suffix(path: str) -> str:
    """Remove a recognized format suffix from *path* so the router can match
    the base route.
    """
    for suffix in _SUFFIX_MAP:
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


# ---------------------------------------------------------------------------
# FastAPI / Starlette middleware
# ---------------------------------------------------------------------------


def _transcode_to_json(raw_body: bytes, fmt: str) -> bytes:
    """A request body in ``fmt`` re-encoded as JSON."""
    return json.dumps(deserialize(raw_body, fmt)).encode("utf-8")


def _transcode_from_json(
    body: bytes, fmt: str, case: str = DEFAULT_CASE, model: Any = None
) -> tuple[bytes, str] | None:
    """A JSON response body re-serialized as ``fmt``, with its media type,
    its field names (as the route's response ``model`` has them) in ``case``,
    or None when the body is not JSON."""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if case != DEFAULT_CASE:
        data = renamed(data, case, None if model is None else (model,))
    serialized, mime = serialize(data, fmt)
    return serialized.encode("utf-8"), mime


def _is_plain_json(start: Message) -> bool:
    """Whether a response's start declares ``application/json`` itself."""
    for name, value in start.get("headers", []):
        if name.lower() == b"content-type":
            media = value.decode("latin-1").split(";")[0].strip().lower()
            return bool(media == MIME_JSON)
    return False


async def _read_capped_body(scope: Scope, receive: Receive, send: Send) -> bytes | None:
    """The whole request body, or None once a response has been sent (a 413
    for a body past the request's cap) or the client has gone."""
    cap = request_body_cap(scope, configured_max_body_bytes())
    parts: list[bytes] = []
    received = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None  # disconnected, or refused by an outer body cap
        chunk = message.get("body", b"")
        received += len(chunk)
        if cap is not None and received > cap:
            await send_body_too_large(send)
            return None
        parts.append(chunk)
        if not message.get("more_body", False):
            return b"".join(parts)


def _replay(body: bytes) -> Receive:
    """A ``receive`` that hands over ``body`` once, then an empty end."""
    sent = False

    async def _receive() -> Message:
        nonlocal sent
        chunk, sent = (b"" if sent else body), True
        return {"type": "http.request", "body": chunk, "more_body": False}

    return _receive


class ContentNegotiationMiddleware:
    """Pure ASGI middleware for multi-format content negotiation.

    * **Request path**: when ``Content-Type`` indicates a non-JSON format,
      the body is deserialized to a Python object and re-encoded as JSON
      before downstream processing (so Pydantic / FastAPI validation works
      unchanged).
    * **Response path**: when the ``Accept`` header or a URL suffix
      requests a non-JSON format, the JSON response body is re-serialized
      to the requested format.

    Implemented as a raw ASGI middleware (not ``BaseHTTPMiddleware``) so
    the request ``receive`` callable can be swapped before Starlette's
    body cache reads it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or any(
                pattern.fullmatch(route_path(scope)) for pattern in _PASS_THROUGH_PATHS
            )
            or asks_for_a_stream(scope)
            or _is_the_openapi_document(scope)
        ):
            await self.app(scope, receive, send)
            return

        headers_raw: list[tuple[bytes, bytes]] = scope.get("headers", [])
        headers = {k.lower(): v for k, v in headers_raw}

        original_path: str = scope.get("path", "")

        # --- suffix rewrite ------------------------------------------------
        suffix_fmt: str | None = None
        for suffix, key in _SUFFIX_MAP.items():
            if original_path.endswith(suffix):
                suffix_fmt = key
                scope["path"] = original_path[: -len(suffix)]
                break

        # --- determine response format early -------------------------------
        accept_value = headers.get(b"accept", b"").decode("latin-1")
        resp_fmt = suffix_fmt or resolve_response_format(accept_value or None)
        case = resolve_field_case(accept_value or None)
        if resp_fmt is None or case is None:
            # 406 Not Acceptable -- short-circuit.
            response = Response(
                content=json.dumps({"detail": "Not Acceptable"}),
                status_code=406,
                media_type=MIME_JSON,
            )
            await response(scope, receive, send)
            return

        # --- request body transcoding --------------------------------------
        content_type_value = headers.get(b"content-type", b"").decode("latin-1")
        req_fmt = resolve_request_format(content_type_value or None)
        method = scope.get("method", "GET")
        if req_fmt == "form" and not any(
            pattern.fullmatch(route_path(scope)) for pattern in _FORM_PATHS
        ):
            req_fmt = None

        file_route: FileRoute | None = None
        media_type = content_type_value.split(";")[0].strip().lower()
        if media_type == MIME_MULTIPART and method in ("POST", "PUT", "PATCH"):
            # Taken only where a field takes a file.
            file_route = route_mark(scope, FILE_ROUTE_ATTRIBUTE)
            req_fmt = None if file_route is None else "multipart"

        if req_fmt is None and method in ("POST", "PUT", "PATCH"):
            response = Response(
                content=json.dumps(
                    {
                        "detail": "Unsupported Media Type",
                        "supported": [
                            f"application/{f}"
                            for f in sorted(set(_MEDIA_TYPE_MAP.values()))
                        ],
                    }
                ),
                status_code=415,
                media_type=MIME_JSON,
            )
            await response(scope, receive, send)
            return

        if (
            req_fmt is not None
            and req_fmt != "json"
            and method in ("POST", "PUT", "PATCH")
        ):
            # Read the whole body, but never past the request's body cap: a
            # body sent without a length is refused as soon as it passes it.
            raw_body = await _read_capped_body(scope, receive, send)
            if raw_body is None:
                return

            json_body = b""
            if raw_body:
                try:
                    # Parsing and re-encoding is CPU work: off the loop.
                    if file_route is not None:
                        json_body = await anyio.to_thread.run_sync(
                            multipart_as_json, raw_body, content_type_value, file_route
                        )
                    else:
                        json_body = await anyio.to_thread.run_sync(
                            _transcode_to_json, raw_body, req_fmt
                        )
                except Exception as error:
                    refused = (
                        error.detail
                        if isinstance(error, HTTPException)
                        else f"Malformed {req_fmt.upper()} request body"
                    )
                    response = Response(
                        content=json.dumps({"detail": refused}),
                        status_code=422,
                        media_type=MIME_JSON,
                    )
                    await response(scope, receive, send)
                    return

                # Patch Content-Type header to application/json.
                scope["headers"] = [
                    (
                        k,
                        (
                            MIME_JSON.encode("latin-1")
                            if k.lower() == b"content-type"
                            else v
                        ),
                    )
                    for k, v in headers_raw
                ]

            # The body is read: downstream reads it (as JSON) from here.
            receive = _replay(json_body)

        # --- response body transcoding -------------------------------------
        if resp_fmt == "json" and case == DEFAULT_CASE:
            # No transcoding needed -- pass through.
            await self.app(scope, receive, send)
            return

        # Capture the response so we can re-serialize the body.
        response_started = False
        untouched = False
        initial_message: dict[str, Any] = {}
        response_body_parts: list[bytes] = []

        async def _capture_send(message: Message) -> None:
            nonlocal response_started, initial_message, untouched
            if message["type"] == "http.response.start" and resp_fmt == "json":
                # Only field names to rename: a file or another standard's
                # document is sent on as it comes, never held.
                untouched = not _is_plain_json(message)
            if untouched:
                await send(message)
                return
            if message["type"] == "http.response.start":
                response_started = True
                initial_message = message  # type: ignore[assignment]
            elif message["type"] == "http.response.body":
                response_body_parts.append(message.get("body", b""))
                if not message.get("more_body", False):
                    # All body chunks collected -- transcode and send.
                    await _flush_response(send)

        async def _flush_response(real_send: Send) -> None:
            body = b"".join(response_body_parts)
            if not body:
                await real_send(initial_message)
                await real_send(
                    {"type": "http.response.body", "body": body, "more_body": False}
                )
                return

            try:
                # Re-serializing is CPU work: off the loop.
                # A refusal is not the route's declared answer.
                model = (
                    getattr(scope.get("route"), "response_model", None)
                    if initial_message.get("status", 200) < 400
                    else None
                )
                transcoded = await anyio.to_thread.run_sync(
                    _transcode_from_json, body, resp_fmt, case, model
                )
            except Exception:
                transcoded = None
            if transcoded is None:
                # Not JSON, or the format cannot hold it: the original body.
                await real_send(initial_message)
                await real_send(
                    {"type": "http.response.body", "body": body, "more_body": False}
                )
                return

            # Rewrite headers with new Content-Type and Content-Length.
            encoded_body, mime = transcoded
            orig_headers = initial_message.get("headers", [])
            new_resp_headers: list[tuple[bytes, bytes]] = []
            for k, v in orig_headers:
                key_lower = k.lower() if isinstance(k, bytes) else k.encode().lower()
                if key_lower in (b"content-type", b"content-length"):
                    continue
                new_resp_headers.append((k, v))
            new_resp_headers.append((b"content-type", mime.encode("latin-1")))
            new_resp_headers.append(
                (b"content-length", str(len(encoded_body)).encode("latin-1"))
            )

            initial_message["headers"] = new_resp_headers
            await real_send(initial_message)
            await real_send(
                {
                    "type": "http.response.body",
                    "body": encoded_body,
                    "more_body": False,
                }
            )

        await self.app(scope, receive, _capture_send)

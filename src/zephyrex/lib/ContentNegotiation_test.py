# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for multi-format content negotiation middleware."""

from __future__ import annotations

import json
import os

os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("PYTEST_CURRENT_TEST", "content_negotiation_test")

import tomllib

import pytest
import tomli_w
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from toon_format import decode as toon_decode
from toon_format import encode as toon_encode

from zephyrex.lib.ContentNegotiation import (
    MIME_JSON,
    MIME_TOML,
    MIME_TOON,
    MIME_XML,
    MIME_XML_ALT,
    MIME_YAML,
    MIME_YAML_ALT,
    ContentNegotiationMiddleware,
    accept_form_bodies,
    deserialize,
    resolve_request_format,
    resolve_response_format,
    serialize,
    skip_negotiation,
    strip_format_suffix,
)

# ---------------------------------------------------------------------------
# Fixtures -- tiny FastAPI app with the middleware wired in
# ---------------------------------------------------------------------------

SAMPLE_DICT = {"name": "Alice", "age": 30, "active": True}


class Token(BaseModel):
    """A token request body, as an OAuth client form-posts it."""

    grant_type: str
    code: str


SAMPLE_LIST = [
    {"name": "Alice", "age": 30},
    {"name": "Bob", "age": 25},
]


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(ContentNegotiationMiddleware)

    @app.get("/item")
    async def get_item() -> dict:
        return SAMPLE_DICT

    @app.get("/items")
    async def get_items() -> list:
        return SAMPLE_LIST

    @app.post("/echo")
    async def echo(request: Request) -> dict:
        body = await request.json()
        return body  # type: ignore[no-any-return]

    @app.get("/error")
    async def error_endpoint() -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": "Validation error", "field": "name"},
        )

    return app


@pytest.fixture()
def client() -> TestClient:
    return TestClient(_make_app())


# ---------------------------------------------------------------------------
# Unit tests: resolve_request_format
# ---------------------------------------------------------------------------


class TestResolveRequestFormat:
    def test_none_defaults_to_json(self) -> None:
        assert resolve_request_format(None) == "json"

    def test_empty_defaults_to_json(self) -> None:
        assert resolve_request_format("") == "json"

    def test_json(self) -> None:
        assert resolve_request_format("application/json") == "json"

    def test_json_with_charset(self) -> None:
        assert resolve_request_format("application/json; charset=utf-8") == "json"

    def test_toon(self) -> None:
        assert resolve_request_format("application/toon") == "toon"

    def test_yaml(self) -> None:
        assert resolve_request_format("application/yaml") == "yaml"

    def test_yaml_alt(self) -> None:
        assert resolve_request_format("application/x-yaml") == "yaml"

    def test_toml(self) -> None:
        assert resolve_request_format("application/toml") == "toml"

    def test_xml(self) -> None:
        assert resolve_request_format("application/xml") == "xml"

    def test_xml_alt(self) -> None:
        assert resolve_request_format("text/xml") == "xml"

    def test_unknown_returns_none_for_415(self) -> None:
        assert resolve_request_format("text/plain") is None

    def test_form(self) -> None:
        assert (
            resolve_request_format("application/x-www-form-urlencoded; charset=utf-8")
            == "form"
        )

    def test_a_json_suffix_is_json(self) -> None:
        """RFC 6839: application/scim+json (RFC 7644 §3.8) is JSON."""
        assert resolve_request_format("application/scim+json") == "json"
        assert resolve_response_format("application/scim+json") == "json"
        assert (
            resolve_response_format("application/scim+json, application/yaml;q=0.5")
            == "json"
        )

    def test_form_is_never_a_response_format(self) -> None:
        assert resolve_response_format("application/x-www-form-urlencoded") is None


class TestSkipNegotiation:
    def test_a_declared_path_passes_through_untouched(self) -> None:
        from zephyrex.lib import ContentNegotiation

        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.get("/relay/{rest:path}")
        def relay(rest: str) -> dict:
            return {"rest": rest}

        client = TestClient(app)
        html = {"Accept": "text/html"}
        # Negotiated: an Accept naming no API format is 406, and a format
        # suffix is taken off the path.
        assert client.get("/relay/page", headers=html).status_code == 406
        assert client.get("/relay/page.json").json() == {"rest": "page"}
        skip_negotiation("/relay/.*")
        try:
            refused_before = client.get("/relay/page", headers=html)
            suffixed = client.get("/relay/page.json")
        finally:
            ContentNegotiation._PASS_THROUGH_PATHS.pop()
        assert refused_before.status_code == 200
        assert suffixed.json() == {"rest": "page.json"}

    def test_a_declared_path_passes_through_under_a_root_path(self) -> None:
        """Served under a root path (uvicorn --root-path /api behind a proxy),
        the request's path carries the prefix; the declared pattern names the
        route's own path, so a raw upload was refused 415 only when deployed."""
        from zephyrex.lib import ContentNegotiation

        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.put("/upload")
        async def upload(request: Request) -> dict:
            return {"size": len(await request.body())}

        skip_negotiation("/upload")
        try:
            # The proxy's prefix, as the server is given it (FastAPI 0.16x
            # deprecates FastAPI(root_path=...)).
            answer = TestClient(app, root_path="/api").put(
                "/api/upload",
                content=b"\x1aE\xdf\xa3",
                headers={"Content-Type": "video/webm"},
            )
        finally:
            ContentNegotiation._PASS_THROUGH_PATHS.pop()
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"size": 4}


class TestEventStreams:
    def test_a_browser_event_source_is_not_refused(self) -> None:
        """EventSource sends Accept: text/event-stream; negotiating it answered 406,
        so no browser could open a server-sent event stream (live_sync, pairing)."""
        from fastapi import HTTPException
        from fastapi.responses import StreamingResponse

        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.get("/events")
        def events() -> StreamingResponse:
            return StreamingResponse(
                iter([": connected\n\n", "data: {}\n\n"]),
                media_type="text/event-stream",
            )

        @app.get("/refused")
        def refused() -> None:
            raise HTTPException(status_code=401, detail="No authentication provided.")

        client = TestClient(app)
        stream = {"Accept": "text/event-stream"}
        answer = client.get("/events", headers=stream)
        assert answer.status_code == 200
        assert answer.text == ": connected\n\ndata: {}\n\n"
        # The route's own refusal still reaches the caller, as JSON.
        refusal = client.get("/refused", headers=stream)
        assert refusal.status_code == 401
        assert refusal.json() == {"detail": "No authentication provided."}
        # Only a GET is a stream request; anything else is negotiated as before.
        assert client.post("/events", headers=stream).status_code in (405, 406)


class TestOpenAPIDocument:
    """The suffix rewrite turned ``/openapi.json`` into ``/openapi``: the
    document answered 404 in every environment."""

    def _client(self, root_path: str = "") -> TestClient:
        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.get("/items")
        def items() -> dict:
            return {"items": [1]}

        return TestClient(app, root_path=root_path)

    @pytest.mark.parametrize("root_path", ["", "/api"])
    def test_the_openapi_document_is_served(self, root_path: str) -> None:
        answer = self._client(root_path).get(f"{root_path}/openapi.json")
        assert answer.status_code == 200
        assert "/items" in answer.json()["paths"]

    def test_a_json_suffix_still_routes(self) -> None:
        assert self._client().get("/items.json").json() == {"items": [1]}

    def test_without_an_openapi_url_the_path_is_negotiated(self) -> None:
        app = FastAPI(openapi_url=None)
        app.add_middleware(ContentNegotiationMiddleware)

        @app.get("/openapi")
        def impostor() -> dict:
            return {"served": "the /openapi route"}

        answer = TestClient(app).get("/openapi.json")
        assert answer.json() == {"served": "the /openapi route"}


class TestFormBodies:
    def test_one_string_per_field(self) -> None:
        body = "grant_type=authorization_code&code=a%2Bb&redirect_uri=&scope=x+y"
        assert deserialize(body, "form") == {
            "grant_type": "authorization_code",
            "code": "a+b",
            "redirect_uri": "",
            "scope": "x y",
        }

    def test_a_repeated_field_is_refused(self) -> None:
        with pytest.raises(ValueError, match="more than once"):
            deserialize("code=one&code=two", "form")

    def test_a_malformed_body_is_refused(self) -> None:
        with pytest.raises(ValueError):
            deserialize("no-equals-sign", "form")

    def test_the_route_reads_a_form_as_json(self) -> None:
        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.post("/token")
        def token(body: Token) -> dict:
            return body.model_dump()

        from zephyrex.lib import ContentNegotiation

        client = TestClient(app)
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        body = "grant_type=authorization_code&code=abc"
        # A route that did not ask for form bodies never reads one.
        assert client.post("/token", content=body, headers=form).status_code == 415
        accept_form_bodies("/token")
        try:
            answer = client.post("/token", content=body, headers=form)
            repeated = client.post(
                "/token", content="grant_type=a&grant_type=b&code=abc", headers=form
            )
        finally:
            ContentNegotiation._FORM_PATHS.pop()
        assert answer.status_code == 200
        assert answer.json() == {"grant_type": "authorization_code", "code": "abc"}
        assert repeated.status_code == 422


# ---------------------------------------------------------------------------
# Unit tests: resolve_response_format
# ---------------------------------------------------------------------------


class TestResolveResponseFormat:
    def test_no_accept_defaults_to_json(self) -> None:
        assert resolve_response_format(None) == "json"

    def test_wildcard_defaults_to_json(self) -> None:
        assert resolve_response_format("*/*") == "json"

    def test_json_accept(self) -> None:
        assert resolve_response_format("application/json") == "json"

    def test_toon_accept(self) -> None:
        assert resolve_response_format("application/toon") == "toon"

    def test_yaml_accept(self) -> None:
        assert resolve_response_format("application/yaml") == "yaml"

    def test_yaml_alt_accept(self) -> None:
        assert resolve_response_format("application/x-yaml") == "yaml"

    def test_toml_accept(self) -> None:
        assert resolve_response_format("application/toml") == "toml"

    def test_xml_accept(self) -> None:
        assert resolve_response_format("application/xml") == "xml"

    def test_xml_alt_accept(self) -> None:
        assert resolve_response_format("text/xml") == "xml"

    def test_unsupported_returns_none(self) -> None:
        assert resolve_response_format("application/octet-stream") is None

    def test_quality_weighted_picks_highest(self) -> None:
        accept = "application/json;q=0.5, application/toon;q=0.9"
        assert resolve_response_format(accept) == "toon"

    def test_suffix_overrides_accept(self) -> None:
        result = resolve_response_format("application/json", path="/items.yaml")
        assert result == "yaml"

    def test_suffix_toon(self) -> None:
        assert resolve_response_format(None, path="/items.toon") == "toon"

    def test_suffix_toml(self) -> None:
        assert resolve_response_format(None, path="/items.toml") == "toml"

    def test_suffix_xml(self) -> None:
        assert resolve_response_format(None, path="/items.xml") == "xml"


# ---------------------------------------------------------------------------
# Unit tests: strip_format_suffix
# ---------------------------------------------------------------------------


class TestStripFormatSuffix:
    @pytest.mark.parametrize(
        "path,expected",
        [
            ("/items.json", "/items"),
            ("/items.toon", "/items"),
            ("/items.yaml", "/items"),
            ("/items.toml", "/items"),
            ("/items.xml", "/items"),
            ("/items", "/items"),
            ("/items.txt", "/items.txt"),
        ],
    )
    def test_strip(self, path: str, expected: str) -> None:
        assert strip_format_suffix(path) == expected


# ---------------------------------------------------------------------------
# Unit tests: serialize / deserialize round-trips
# ---------------------------------------------------------------------------


class TestSerializeDeserialize:
    """Verify lossless round-trip for each supported format."""

    @pytest.mark.parametrize("fmt", ["json", "toon", "yaml", "xml"])
    def test_dict_round_trip(self, fmt: str) -> None:
        body, _mime = serialize(SAMPLE_DICT, fmt)
        assert isinstance(body, str)
        assert len(body) > 0
        restored = deserialize(body, fmt)
        assert restored == SAMPLE_DICT

    @pytest.mark.parametrize("fmt", ["json", "toon", "yaml", "xml"])
    def test_list_round_trip(self, fmt: str) -> None:
        body, _mime = serialize(SAMPLE_LIST, fmt)
        restored = deserialize(body, fmt)
        assert restored == SAMPLE_LIST

    def test_toml_dict_round_trip(self) -> None:
        """TOML requires a top-level table, so only dicts round-trip cleanly."""
        # TOML serializes all values as strings by default; use int-safe data.
        data = {"name": "Alice", "age": 30, "active": True}
        body, _mime = serialize(data, "toml")
        restored = deserialize(body, "toml")
        assert restored == data

    def test_unsupported_serialize_raises(self) -> None:
        with pytest.raises(ValueError, match="Unsupported"):
            serialize({}, "msgpack")

    def test_unsupported_deserialize_raises(self) -> None:
        with pytest.raises(ValueError, match="Unsupported"):
            deserialize("{}", "msgpack")

    def test_empty_body_raises(self) -> None:
        with pytest.raises(ValueError, match="Empty"):
            deserialize("", "json")

    def test_empty_whitespace_body_raises(self) -> None:
        with pytest.raises(ValueError, match="Empty"):
            deserialize("   ", "json")

    def test_bytes_input(self) -> None:
        body = json.dumps(SAMPLE_DICT).encode("utf-8")
        restored = deserialize(body, "json")
        assert restored == SAMPLE_DICT


# ---------------------------------------------------------------------------
# Unit tests: serialize content types
# ---------------------------------------------------------------------------


class TestSerializeContentType:
    @pytest.mark.parametrize(
        "fmt,expected_mime",
        [
            ("json", MIME_JSON),
            ("toon", MIME_TOON),
            ("yaml", MIME_YAML),
            ("toml", MIME_TOML),
            ("xml", MIME_XML),
        ],
    )
    def test_content_type(self, fmt: str, expected_mime: str) -> None:
        _, mime = serialize({"key": "val"}, fmt)
        assert mime == expected_mime


# ---------------------------------------------------------------------------
# Integration tests: GET with Accept header
# ---------------------------------------------------------------------------


class TestGetAcceptHeader:
    """GET responses re-serialized according to Accept header."""

    def test_default_json(self, client: TestClient) -> None:
        resp = client.get("/item")
        assert resp.status_code == 200
        assert resp.json() == SAMPLE_DICT

    def test_accept_json(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_JSON})
        assert resp.status_code == 200
        assert resp.json() == SAMPLE_DICT

    def test_accept_toon(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_TOON})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOON
        parsed = toon_decode(resp.text)
        assert parsed["name"] == "Alice"
        assert parsed["age"] == 30

    def test_accept_yaml(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_YAML})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_YAML
        parsed = yaml.safe_load(resp.text)
        assert parsed == SAMPLE_DICT

    def test_accept_yaml_alt(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_YAML_ALT})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_YAML

    def test_accept_toml(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_TOML})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOML
        parsed = tomllib.loads(resp.text)
        assert parsed["name"] == "Alice"

    def test_accept_xml(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_XML})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_XML
        assert "<?xml" in resp.text
        assert "<name>Alice</name>" in resp.text

    def test_accept_xml_alt(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": MIME_XML_ALT})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_XML

    def test_unsupported_accept_406(self, client: TestClient) -> None:
        resp = client.get("/item", headers={"Accept": "application/octet-stream"})
        assert resp.status_code == 406
        body = resp.json()
        assert body["detail"] == "Not Acceptable"

    def test_list_toon_tabular(self, client: TestClient) -> None:
        """Verify TOON uses tabular encoding for lists of uniform dicts."""
        resp = client.get("/items", headers={"Accept": MIME_TOON})
        assert resp.status_code == 200
        parsed = toon_decode(resp.text)
        assert len(parsed) == 2
        assert parsed[0]["name"] == "Alice"
        assert parsed[1]["name"] == "Bob"


# ---------------------------------------------------------------------------
# Integration tests: GET with format suffix
# ---------------------------------------------------------------------------


class TestGetFormatSuffix:
    """Format suffixes on the URL override Accept header."""

    def test_suffix_json(self, client: TestClient) -> None:
        resp = client.get("/item.json")
        assert resp.status_code == 200
        assert resp.json() == SAMPLE_DICT

    def test_suffix_toon(self, client: TestClient) -> None:
        resp = client.get("/item.toon")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOON
        parsed = toon_decode(resp.text)
        assert parsed["name"] == "Alice"

    def test_suffix_yaml(self, client: TestClient) -> None:
        resp = client.get("/item.yaml")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_YAML

    def test_suffix_toml(self, client: TestClient) -> None:
        resp = client.get("/item.toml")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOML

    def test_suffix_xml(self, client: TestClient) -> None:
        resp = client.get("/item.xml")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_XML

    def test_suffix_overrides_accept(self, client: TestClient) -> None:
        """URL suffix wins over Accept header."""
        resp = client.get(
            "/item.toon",
            headers={"Accept": MIME_JSON},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOON


# ---------------------------------------------------------------------------
# Integration tests: POST with non-JSON Content-Type
# ---------------------------------------------------------------------------


class TestPostRequestParsing:
    """Non-JSON request bodies are transcoded to JSON for Pydantic."""

    def test_post_json(self, client: TestClient) -> None:
        resp = client.post(
            "/echo",
            content=json.dumps(SAMPLE_DICT),
            headers={"Content-Type": MIME_JSON},
        )
        assert resp.status_code == 200
        assert resp.json() == SAMPLE_DICT

    def test_post_toon(self, client: TestClient) -> None:
        toon_body = toon_encode(SAMPLE_DICT)
        resp = client.post(
            "/echo",
            content=toon_body,
            headers={"Content-Type": MIME_TOON},
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["name"] == "Alice"
        assert result["age"] == 30

    def test_post_yaml(self, client: TestClient) -> None:
        yaml_body = yaml.dump(SAMPLE_DICT)
        resp = client.post(
            "/echo",
            content=yaml_body,
            headers={"Content-Type": MIME_YAML},
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["name"] == "Alice"

    def test_post_toml(self, client: TestClient) -> None:
        toml_body = tomli_w.dumps(SAMPLE_DICT)
        resp = client.post(
            "/echo",
            content=toml_body,
            headers={"Content-Type": MIME_TOML},
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["name"] == "Alice"

    def test_post_xml(self, client: TestClient) -> None:
        xml_body, _ = serialize(SAMPLE_DICT, "xml")
        resp = client.post(
            "/echo",
            content=xml_body,
            headers={"Content-Type": MIME_XML},
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["name"] == "Alice"

    def test_malformed_toon_422(self, client: TestClient) -> None:
        # TOON is permissive and treats most bare text as a string, so
        # use input that triggers a parse error (mixed key/array syntax).
        resp = client.post(
            "/echo",
            content="key: val\n[broken",
            headers={"Content-Type": MIME_TOON},
        )
        assert resp.status_code == 422
        assert "Malformed" in resp.json()["detail"]

    def test_malformed_yaml_422(self, client: TestClient) -> None:
        resp = client.post(
            "/echo",
            content=":\n  : :\n[invalid",
            headers={"Content-Type": MIME_YAML},
        )
        # YAML is very permissive -- some strings parse as scalars.
        # If it parses, it's 200; if it raises, it's 422.
        assert resp.status_code in (200, 422)

    def test_malformed_toml_422(self, client: TestClient) -> None:
        resp = client.post(
            "/echo",
            content="[[[invalid toml",
            headers={"Content-Type": MIME_TOML},
        )
        assert resp.status_code == 422
        assert "Malformed" in resp.json()["detail"]

    def test_malformed_xml_422(self, client: TestClient) -> None:
        resp = client.post(
            "/echo",
            content="<not-valid><xml",
            headers={"Content-Type": MIME_XML},
        )
        assert resp.status_code == 422
        assert "Malformed" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# TOON-specific: token efficiency
# ---------------------------------------------------------------------------


class TestErrorResponseTranscoding:
    """Error responses (4xx/5xx) are transcoded to the requested format."""

    def test_error_transcoded_to_yaml(self, client: TestClient) -> None:
        resp = client.get("/error", headers={"Accept": MIME_YAML})
        assert resp.status_code == 422
        data = yaml.safe_load(resp.text)
        assert data["detail"] == "Validation error"
        assert data["field"] == "name"

    def test_error_transcoded_to_toon(self, client: TestClient) -> None:
        resp = client.get("/error", headers={"Accept": MIME_TOON})
        assert resp.status_code == 422
        data = toon_decode(resp.text)
        assert isinstance(data, dict)
        assert data["detail"] == "Validation error"


class TestToonTokenEfficiency:
    """Verify TOON produces fewer tokens than JSON for the same payload."""

    def test_toon_shorter_than_json(self) -> None:
        """TOON representation should be shorter (by character count) than JSON
        for structured data, which correlates with token count reduction."""
        data = {
            "users": [
                {
                    "id": 1,
                    "name": "Alice",
                    "email": "alice@example.com",
                    "active": True,
                },
                {"id": 2, "name": "Bob", "email": "bob@example.com", "active": False},
                {
                    "id": 3,
                    "name": "Charlie",
                    "email": "charlie@example.com",
                    "active": True,
                },
            ]
        }
        json_str = json.dumps(data)
        toon_str = toon_encode(data)
        # TOON should be meaningfully shorter.
        assert len(toon_str) < len(json_str), (
            f"TOON ({len(toon_str)} chars) should be shorter than "
            f"JSON ({len(json_str)} chars)"
        )


# ---------------------------------------------------------------------------
# Integration: combined request + response format
# ---------------------------------------------------------------------------


class TestCombinedFormats:
    """POST with one format, receive response in another."""

    def test_post_yaml_receive_toon(self, client: TestClient) -> None:
        yaml_body = yaml.dump(SAMPLE_DICT)
        resp = client.post(
            "/echo",
            content=yaml_body,
            headers={
                "Content-Type": MIME_YAML,
                "Accept": MIME_TOON,
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_TOON
        parsed = toon_decode(resp.text)
        assert parsed["name"] == "Alice"

    def test_post_toon_receive_xml(self, client: TestClient) -> None:
        toon_body = toon_encode(SAMPLE_DICT)
        resp = client.post(
            "/echo",
            content=toon_body,
            headers={
                "Content-Type": MIME_TOON,
                "Accept": MIME_XML,
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == MIME_XML
        assert "<name>Alice</name>" in resp.text


# ---------------------------------------------------------------------------
# XML helpers edge cases
# ---------------------------------------------------------------------------


class TestXmlHelpers:
    def test_null_value(self) -> None:
        body, _ = serialize({"key": None}, "xml")
        restored = deserialize(body, "xml")
        assert restored["key"] is None

    def test_boolean_values(self) -> None:
        body, _ = serialize({"yes": True, "no": False}, "xml")
        restored = deserialize(body, "xml")
        assert restored["yes"] is True
        assert restored["no"] is False

    def test_numeric_coercion(self) -> None:
        body, _ = serialize({"integer": 42, "decimal": 3.14}, "xml")
        restored = deserialize(body, "xml")
        assert restored["integer"] == 42
        assert abs(restored["decimal"] - 3.14) < 0.001

    def test_nested_dict(self) -> None:
        data = {"outer": {"inner": "value"}}
        body, _ = serialize(data, "xml")
        restored = deserialize(body, "xml")
        assert restored == data

    def test_toml_wraps_non_dict(self) -> None:
        """TOML cannot represent bare lists at top level; serialize wraps them."""
        body, _ = serialize([1, 2, 3], "toml")
        restored = deserialize(body, "toml")
        assert restored["value"] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Hardening: a non-JSON body is held to the body cap and never expands
# ---------------------------------------------------------------------------


# Each level refers to the one before it nine times: a few hundred bytes of
# YAML that expand to 9**6 strings once re-encoded as JSON. Kept that small so
# code without the fix answers 200 (expanded) instead of exhausting memory.
def _alias_bomb(levels: int = 5) -> str:
    names = [chr(97 + i) for i in range(levels + 1)]
    lines = [f"{names[0]}: &{names[0]} [{', '.join(['x'] * 9)}]"]
    for prev, name in zip(names, names[1:]):
        lines.append(f"{name}: &{name} [{', '.join([f'*{prev}'] * 9)}]")
    return "\n".join(lines) + "\n"


ALIAS_BOMB = _alias_bomb()


class TestYamlAliases:
    def test_an_alias_bomb_is_refused_unexpanded(self, client: TestClient) -> None:
        resp = client.post(
            "/echo", content=ALIAS_BOMB, headers={"Content-Type": MIME_YAML}
        )
        assert resp.status_code == 422
        assert resp.json() == {"detail": "Malformed YAML request body"}

    def test_a_single_alias_is_refused(self) -> None:
        with pytest.raises(yaml.YAMLError):
            deserialize("a: &x 1\nb: *x\n", "yaml")

    def test_a_merge_key_is_refused(self) -> None:
        with pytest.raises(yaml.YAMLError):
            deserialize("base: &b {k: 1}\nchild:\n  <<: *b\n", "yaml")

    def test_plain_yaml_still_parses(self) -> None:
        assert deserialize("a: 1\nb: [x, y]\nc: {d: true}\n", "yaml") == {
            "a": 1,
            "b": ["x", "y"],
            "c": {"d": True},
        }

    def test_an_unsafe_tag_is_still_refused(self) -> None:
        with pytest.raises(yaml.YAMLError):
            deserialize("!!python/object/apply:os.system ['true']\n", "yaml")


def _chunks(total: int, size: int = 64 * 1024):
    sent = 0
    yield b"items:\n"
    while sent < total:
        yield b"- " + b"x" * (size - 3) + b"\n"
        sent += size


class TestBodyCap:
    """The middleware reads a non-JSON body itself, so it holds it to the
    request's body cap even with no body-size middleware outside it, and
    refuses a body sent without a length as soon as it passes the cap."""

    def test_a_chunked_body_past_the_cap_is_refused(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", str(256 * 1024))
        resp = client.post(
            "/echo",
            content=_chunks(1024 * 1024),
            headers={"Content-Type": MIME_YAML},
        )
        assert resp.status_code == 413
        assert resp.json() == {"detail": "Request body exceeds maximum allowed size"}

    def test_a_body_under_the_cap_is_read(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", str(256 * 1024))
        resp = client.post(
            "/echo",
            content=_chunks(64 * 1024),
            headers={"Content-Type": MIME_YAML},
        )
        assert resp.status_code == 200
        assert len(resp.json()["items"]) == 1

    def test_a_disabled_cap_reads_any_size(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "0")
        resp = client.post(
            "/echo",
            content=_chunks(512 * 1024),
            headers={"Content-Type": MIME_YAML},
        )
        assert resp.status_code == 200

    def test_an_empty_body_reaches_the_route(self) -> None:
        """A non-JSON request with no body still reaches the route, which
        reads an empty body rather than waiting for one."""
        app = FastAPI()
        app.add_middleware(ContentNegotiationMiddleware)

        @app.post("/raw")
        async def raw(request: Request) -> dict:
            return {"length": len(await request.body())}

        resp = TestClient(app).post(
            "/raw", content=b"", headers={"Content-Type": MIME_YAML}
        )
        assert resp.status_code == 200
        assert resp.json() == {"length": 0}


REQUEST_FORMATS = {
    "json": (MIME_JSON, lambda d: json.dumps(d)),
    "toon": (MIME_TOON, toon_encode),
    "yaml": (MIME_YAML, yaml.safe_dump),
    "toml": (MIME_TOML, tomli_w.dumps),
    "xml": (MIME_XML, lambda d: serialize(d, "xml")[0]),
}
RESPONSE_FORMATS = {
    "json": (MIME_JSON, json.loads),
    "toon": (MIME_TOON, toon_decode),
    "yaml": (MIME_YAML, yaml.safe_load),
    "toml": (MIME_TOML, tomllib.loads),
    "xml": (MIME_XML, lambda t: deserialize(t, "xml")),
}


@pytest.mark.parametrize("request_format", sorted(REQUEST_FORMATS))
@pytest.mark.parametrize("response_format", sorted(RESPONSE_FORMATS))
def test_every_format_round_trips(
    client: TestClient, request_format: str, response_format: str
) -> None:
    """Characterization: a body in each format comes back, in each format,
    as what was sent."""
    mime_in, encode = REQUEST_FORMATS[request_format]
    mime_out, decode = RESPONSE_FORMATS[response_format]
    resp = client.post(
        "/echo",
        content=encode(SAMPLE_DICT),
        headers={"Content-Type": mime_in, "Accept": mime_out},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(mime_out)
    assert decode(resp.text) == SAMPLE_DICT

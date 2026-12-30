# SPDX-License-Identifier: AGPL-3.0-or-later
"""File fields: one file, as base64 in JSON or as itself in multipart."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Annotated, Any, ClassVar, Dict, List, Optional

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from zephyrex.lib import ContentNegotiation, FileFields
from zephyrex.lib.ContentNegotiation import ContentNegotiationMiddleware
from zephyrex.lib.FileFields import (
    MIME_MULTIPART,
    FileField,
    FileRoute,
    file_bytes,
    file_fields,
    takes_files,
)
from zephyrex.pydantic2.fastapi import create_router_from_manager
from zephyrex.pydantic2.fastapi.query import _multiformat_request_body_extra
from zephyrex.pydantic2.fastapi.routes import _file_route
from zephyrex.pydantic2.fastapi.routes_test import WidgetManager, _network, _Registry

PNG = b"\x89PNG\r\n\x1a\n"
LIMIT = 64


class Picture(BaseModel):
    title: str
    picture: Annotated[
        str, FileField(max_bytes=LIMIT, begins_with=(PNG,), name_field="filename")
    ]
    filename: str = "picture"
    tags: List[str] = []


class MaybePicture(BaseModel):
    title: Optional[str] = None
    picture: Optional[Annotated[str, FileField(max_bytes=LIMIT)]] = None


class Plain(BaseModel):
    title: str


def encoded(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(ContentNegotiationMiddleware)
    router = APIRouter(prefix="/v1")

    @router.post("/picture")
    @takes_files(FileRoute.of(Picture))
    async def picture(body: Picture) -> Dict[str, Any]:
        return body.model_dump()

    @router.put("/record/{id}")
    @takes_files(FileRoute.of(MaybePicture, "record"))
    async def record(id: str, request: Request) -> Any:
        return await request.json()

    @router.post("/plain")
    @takes_files(FileRoute.of(Plain))
    async def plain(body: Plain) -> Dict[str, Any]:
        return body.model_dump()

    app.include_router(router)
    return TestClient(app)


class TestTheField:
    def test_a_file_within_its_limit_is_kept_as_sent(self) -> None:
        content = PNG + b"x" * (LIMIT - len(PNG))
        made = Picture(title="t", picture=encoded(content))
        assert file_bytes(made.picture) == content

    @pytest.mark.parametrize(
        "text, why",
        [
            ("", "empty"),
            ("not base64!", "not base64"),
            ("abc", "not base64"),
            (encoded(PNG + b"x" * LIMIT), "at most 64 bytes"),
            (encoded(b"GIF89a"), "type"),
        ],
        ids=["empty", "not-base64", "cut-short", "too-large", "another-type"],
    )
    def test_what_is_refused(self, text: str, why: str) -> None:
        with pytest.raises(ValidationError, match=why):
            Picture(title="t", picture=text)

    def test_one_byte_over_is_refused(self) -> None:
        MaybePicture(picture=encoded(b"x" * LIMIT))
        with pytest.raises(ValidationError, match="at most"):
            MaybePicture(picture=encoded(b"x" * (LIMIT + 1)))

    def test_an_optional_file_is_found_and_may_be_absent(self) -> None:
        assert set(file_fields(MaybePicture)) == {"picture"}
        assert MaybePicture(picture=None).picture is None

    def test_a_model_without_one_has_no_file_route(self) -> None:
        assert FileRoute.of(Plain) is None
        assert FileRoute.of(None) is None


class TestMultipart:
    def test_the_file_and_its_fields_reach_the_route(self, client: TestClient) -> None:
        answer = client.post(
            "/v1/picture",
            data={"title": "Boat"},
            files={
                "picture": ("boat.png", PNG + b"1", "image/png"),
                "tags": ("blob", json.dumps(["a", "b"]), "application/json"),
            },
        )
        assert answer.status_code == 200, answer.text
        assert answer.json() == {
            "title": "Boat",
            "picture": encoded(PNG + b"1"),
            "filename": "boat.png",
            "tags": ["a", "b"],
        }

    def test_a_sent_name_wins_over_the_files_own(self, client: TestClient) -> None:
        answer = client.post(
            "/v1/picture",
            data={"title": "Boat", "filename": "mine.png"},
            files={"picture": ("boat.png", PNG, "image/png")},
        )
        assert answer.json()["filename"] == "mine.png"

    def test_a_record_goes_under_its_name(self, client: TestClient) -> None:
        answer = client.put(
            "/v1/record/1", data={"title": "New"}, files={"picture": ("p", b"x")}
        )
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"record": {"title": "New", "picture": encoded(b"x")}}

    def test_json_is_still_taken(self, client: TestClient) -> None:
        answer = client.post(
            "/v1/picture", json={"title": "Boat", "picture": encoded(PNG)}
        )
        assert answer.status_code == 200, answer.text

    @pytest.mark.parametrize(
        "files",
        [
            {"picture": ("p.png", b"GIF89a", "image/png")},
            {"picture": ("p.png", PNG + b"x" * LIMIT, "image/png")},
            {"picture": ("p.png", b"", "image/png")},
            {"picture": ("p.png", PNG), "title": ("t.txt", b"Boat", "text/plain")},
            {"picture": ("p.png", PNG), "tags": ("b", b"[", "application/json")},
            [("picture", ("a.png", PNG)), ("picture", ("b.png", PNG))],
        ],
        ids=[
            "claims-a-type-it-is-not",
            "too-large",
            "empty",
            "file-for-a-text-field",
            "bad-json-part",
            "sent-twice",
        ],
    )
    def test_what_is_refused(self, client: TestClient, files: Any) -> None:
        answer = client.post("/v1/picture", data={"title": "Boat"}, files=files)
        assert answer.status_code == 422, answer.text

    def test_too_large_a_file_is_refused_before_it_is_encoded(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def encode(content: bytes) -> bytes:
            raise AssertionError("encoded")

        monkeypatch.setattr(FileFields.base64, "b64encode", encode)
        big = {"picture": ("p.png", PNG + b"x" * LIMIT, "image/png")}
        answer = client.post("/v1/picture", data={"title": "Boat"}, files=big)
        assert answer.status_code == 422, answer.text
        assert "at most 64 bytes" in answer.text

    def test_the_body_is_read_off_the_event_loop(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        on_loop: List[bool] = []
        read = ContentNegotiation.multipart_as_json

        def watched(*args: Any) -> bytes:
            try:
                asyncio.get_running_loop()
                on_loop.append(True)
            except RuntimeError:
                on_loop.append(False)
            return read(*args)

        monkeypatch.setattr(ContentNegotiation, "multipart_as_json", watched)
        files = {"picture": ("p.png", PNG, "image/png")}
        answer = client.post("/v1/picture", data={"title": "Boat"}, files=files)
        assert answer.status_code == 200, answer.text
        assert on_loop == [False]

    def test_a_malformed_body_is_422(self, client: TestClient) -> None:
        for content_type in (MIME_MULTIPART, f"{MIME_MULTIPART}; boundary=b"):
            answer = client.post(
                "/v1/picture",
                content=b"nothing like it",
                headers={"Content-Type": content_type},
            )
            assert answer.status_code == 422, answer.text

    def test_a_route_without_a_file_field_refuses_it(self, client: TestClient) -> None:
        answer = client.post("/v1/plain", files={"title": ("t", b"x")})
        assert answer.status_code == 415, answer.text


class PhotoModel(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    picture: Optional[str] = None

    Manager: ClassVar[Any] = None

    class Create(MaybePicture):
        pass


class PhotoCreate(BaseModel):
    photo: PhotoModel.Create


class PhotoUpdate(BaseModel):
    photo: PhotoModel.Create
    include: Optional[List[str]] = None
    fields: Optional[List[str]] = None


PHOTO_NETWORK = _network(PhotoModel, "photo", "photos")
setattr(PHOTO_NETWORK, "POST", PhotoCreate)
setattr(PHOTO_NETWORK, "PUT", PhotoUpdate)
setattr(PhotoModel, "Network", PHOTO_NETWORK)


class PhotoManager(WidgetManager):
    _model = PhotoModel
    prefix = "/v1/photo"
    rows: ClassVar[Dict[str, Any]] = {}
    created: ClassVar[List[Dict[str, Any]]] = []


class TestGeneratedRoutes:
    """A record's create and update, from the body model they are built with."""

    def test_a_record_is_created_and_updated_with_its_file(self) -> None:
        registry = _Registry(PhotoModel)
        app = FastAPI()
        app.state.model_registry = registry
        app.add_middleware(ContentNegotiationMiddleware)
        app.include_router(create_router_from_manager(PhotoManager, registry))
        client = TestClient(app)

        made = client.post(
            "/v1/photo", data={"title": "Boat"}, files={"picture": ("b", b"one")}
        )
        assert made.status_code == 201, made.text
        photo = made.json()["photo"]
        assert (photo["title"], photo["picture"]) == ("Boat", encoded(b"one"))

        changed = client.put(
            f"/v1/photo/{photo['id']}", files={"picture": ("b", b"two")}
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["photo"]["picture"] == encoded(b"two")
        assert changed.json()["photo"]["title"] == "Boat"

        searched = client.post("/v1/photo/search", files={"picture": ("b", b"x")})
        assert searched.status_code == 415, searched.text

    def test_the_record_is_found_under_its_name(self) -> None:
        body = SimpleNamespace(
            model_fields={"photo": SimpleNamespace(annotation=Picture)}
        )
        route = _file_route(body, "photo")
        assert route is not None
        assert route.envelope == "photo"
        assert set(route.fields) == {"picture"}
        assert _file_route(body, "other") is None

    def test_the_document_offers_multipart_only_for_files(self) -> None:
        with_files = _multiformat_request_body_extra(FileRoute.of(Picture))
        schema = with_files["requestBody"]["content"][MIME_MULTIPART]["schema"]
        assert schema["properties"]["picture"] == {"type": "string", "format": "binary"}
        assert set(schema["required"]) == {"title", "picture"}
        without = _multiformat_request_body_extra()
        assert MIME_MULTIPART not in without["requestBody"]["content"]

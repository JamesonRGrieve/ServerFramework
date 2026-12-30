# SPDX-License-Identifier: AGPL-3.0-or-later
"""A file as a field of a request, sent as it is or as base64.

A field that takes a file says so on the model a route reads (a custom
route's ``input_model``, a record's ``Create`` or ``Update``)::

    class Recording(BaseModel):
        title: str
        audio: Annotated[str, FileField(max_bytes=5 * 1024 * 1024)]

JSON carries the file as base64, a third larger. The same route also takes
``multipart/form-data``, as an HTML form or ``FormData`` sends it: the file is
a part of its own bytes, every other field a part of text (or, for a list or
an object, a ``Blob`` of type ``application/json``). Either way the
method is handed the same model, the file as base64 (:func:`file_bytes`
decodes it), after the same checks: at most ``max_bytes``, not empty, and
beginning as one of ``begins_with`` when that is given. A type the client
only claims is never taken for one.

A route with no file field refuses multipart (415), and an upload is held to
the app's request cap (``MAX_REQUEST_BODY_BYTES``) like any other body. A
larger file belongs to a ``raw_body`` route, which reads it once it knows who
is sending.
"""

import asyncio
import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    TypeVar,
    get_args,
)

from fastapi import HTTPException
from pydantic_core import core_schema
from starlette.datastructures import Headers, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

_Endpoint = TypeVar("_Endpoint")

MIME_MULTIPART = "multipart/form-data"
# Set on a route's endpoint: the FileRoute its body is read by.
FILE_ROUTE_ATTRIBUTE = "__zephyrex_file_route__"
# The parts of one upload that aren't its files, as text and as JSON.
MAX_TEXT_PARTS = 200
MAX_JSON_PARTS = 50
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_BASE64_OF_START = 64


def file_bytes(text: str) -> bytes:
    """The file a file field holds."""
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The file is not base64") from None


@dataclass(frozen=True)
class FileField:
    """Marks a ``str`` field as taking a file (``Annotated[str, FileField(...)]``)."""

    max_bytes: int
    # How the file may begin (its format's signature); empty: anyhow.
    begins_with: Tuple[bytes, ...] = ()
    # The field that takes an uploaded file's own name, unless it is sent.
    name_field: Optional[str] = None

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return core_schema.no_info_after_validator_function(
            self._checked, handler(source)
        )

    def _checked(self, text: Optional[str]) -> Optional[str]:
        if text is None:
            return None
        if not text:
            raise ValueError("The file is empty")
        if len(text) % 4 or not _BASE64.fullmatch(text):
            raise ValueError("The file is not base64")
        size = len(text) // 4 * 3 - text[-2:].count("=")
        if size > self.max_bytes:
            raise ValueError(f"The file may be at most {self.max_bytes} bytes")
        if self.begins_with and not file_bytes(text[:_BASE64_OF_START]).startswith(
            self.begins_with
        ):
            raise ValueError("The file is not of a type taken here")
        return text


def _markers(annotation: Any) -> Iterator[FileField]:
    for part in get_args(annotation):
        if isinstance(part, FileField):
            yield part
        else:
            yield from _markers(part)


def file_fields(model: Any) -> Dict[str, FileField]:
    """The fields of a model that take a file."""
    found: Dict[str, FileField] = {}
    for name, field in (getattr(model, "model_fields", None) or {}).items():
        marked = [m for m in field.metadata if isinstance(m, FileField)]
        marked.extend(_markers(field.annotation))
        if marked:
            found[name] = marked[0]
    return found


@dataclass(frozen=True)
class FileRoute:
    """What a route that takes files reads from a multipart body."""

    model: Any
    fields: Mapping[str, FileField]
    # The key the body's fields go under (a record's own name); None: none.
    envelope: Optional[str] = None

    @classmethod
    def of(cls, model: Any, envelope: Optional[str] = None) -> Optional["FileRoute"]:
        """None when the model takes no file."""
        fields = file_fields(model)
        return cls(model, fields, envelope) if fields else None

    def schema(self) -> Dict[str, Any]:
        """The multipart body, for the OpenAPI document."""
        schema = self.model.model_json_schema()
        properties: Dict[str, Any] = {}
        for name, about in schema.get("properties", {}).items():
            if name in self.fields:
                properties[name] = {"type": "string", "format": "binary"}
            elif "$ref" in json.dumps(about):
                # Its parts are described in the JSON body's schema.
                properties[name] = {"type": "object"}
            else:
                properties[name] = about
        return {
            "type": "object",
            "properties": properties,
            "required": schema.get("required", []),
        }


def takes_files(route: Optional[FileRoute]) -> Callable[[_Endpoint], _Endpoint]:
    """Have the decorated endpoint's route take multipart bodies too, read by
    ``route`` (None: no change)."""

    def mark(endpoint: _Endpoint) -> _Endpoint:
        if route is not None:
            setattr(endpoint, FILE_ROUTE_ATTRIBUTE, route)
        return endpoint

    return mark


def _refused(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def multipart_as_json(body: bytes, content_type: str, route: FileRoute) -> bytes:
    """A multipart body as the JSON its route reads; an HTTPException (422)
    for one that can't be. CPU work: call it on a thread of its own, never on
    the event loop."""
    return asyncio.run(_as_json(body, content_type, route))


async def _as_json(body: bytes, content_type: str, route: FileRoute) -> bytes:

    async def once() -> Any:
        yield body

    parser = MultiPartParser(
        Headers({"content-type": content_type}),
        once(),
        max_files=len(route.fields) + MAX_JSON_PARTS,
        max_fields=MAX_TEXT_PARTS,
    )
    try:
        form = await parser.parse()
    except (MultiPartException, KeyError, ValueError):
        raise _refused("Malformed multipart request body") from None
    try:
        fields = await _fields(form.multi_items(), route)
    finally:
        await form.close()
    whole = fields if route.envelope is None else {route.envelope: fields}
    return json.dumps(whole).encode("utf-8")


async def _fields(parts: List[Tuple[str, Any]], route: FileRoute) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    names: Dict[str, str] = {}
    for name, part in parts:
        if name in fields:
            raise _refused(f"Form field {name!r} given more than once")
        if not isinstance(part, UploadFile):
            fields[name] = part
            continue
        marked = route.fields.get(name)
        if marked is not None and (part.size or 0) > marked.max_bytes:
            # Before it is copied and encoded, not after.
            raise _refused(f"{name!r} may be at most {marked.max_bytes} bytes")
        content = await part.read()
        if marked is not None:
            fields[name] = base64.b64encode(content).decode("ascii")
            if marked.name_field and part.filename:
                names[marked.name_field] = part.filename
        elif (part.content_type or "").split(";")[0].strip() == "application/json":
            try:
                fields[name] = json.loads(content)
            except (ValueError, RecursionError):
                raise _refused(f"Form field {name!r} is not JSON") from None
        else:
            raise _refused(f"{name!r} doesn't take a file")
    return {**names, **fields}

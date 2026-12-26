# SPDX-License-Identifier: AGPL-3.0-or-later
"""Validation failures found by hand, answered as the routes answer a model's.

A body that fails a route's model is answered 422 with the error envelope
``{"message": "Validation error", "code": "validation_error", "errors":
[...]}``, each error Pydantic's ``{type, loc, msg}``: what failed, where and
why (``handle_resource_operation_error``). A check the model cannot make
(exactly one of two fields, a value from a loaded set, an id that may not
name its own record) raises the same 422 through :func:`field_error`, so a
client reads every validation failure one way; its ``message`` is the
check's own words rather than "Validation error".

A 400 stays for a request that cannot be read at all (JSON that does not
parse) and for answers a protocol fixes (OAuth, SAML, Kerberos).
"""

from typing import Any, Dict, Iterable, List, Sequence, Union

from fastapi import HTTPException, status

# Where a value came from, as FastAPI writes it: ("body", "email"),
# ("query", "cursor"), ("path", "id"), or deeper ("body", "items", 0).
Location = Sequence[Union[str, int]]

# Pydantic's type for a check a validator made, the default here.
VALUE_ERROR = "value_error"
# Pydantic's type for a required value that is absent.
MISSING = "missing"

VALIDATION_MESSAGE = "Validation error"
VALIDATION_CODE = "validation_error"


def validation_entry(
    loc: Location, msg: str, type: str = VALUE_ERROR
) -> Dict[str, Any]:
    """One failure, as an entry of a 422's ``errors``."""
    return {"type": type, "loc": list(loc), "msg": msg}


def field_errors(entries: Iterable[Dict[str, Any]]) -> HTTPException:
    """The 422 for ``entries`` (made by :func:`validation_entry`), to raise.
    Its ``message`` is their own words, joined: a client that shows only
    the message (client-framework does) still says why."""
    errors: List[Dict[str, Any]] = list(entries)
    message = "; ".join(str(entry["msg"]) for entry in errors)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "message": message or VALIDATION_MESSAGE,
            "code": VALIDATION_CODE,
            "errors": errors,
        },
    )


def field_error(loc: Location, msg: str, type: str = VALUE_ERROR) -> HTTPException:
    """The 422 for one failure at ``loc``, to raise:
    ``raise field_error(("body", "team_id"), "Team ID is required", MISSING)``.
    """
    return field_errors([validation_entry(loc, msg, type)])

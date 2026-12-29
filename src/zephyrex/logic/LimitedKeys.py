# SPDX-License-Identifier: AGPL-3.0-or-later
"""API keys that reach one record only, such as one agent.

A limited key is no sign-in: it authenticates no request on any ordinary
route, REST or GraphQL, and relying services asking ``/validate`` are told
it isn't valid. Only a route made for it takes it, by asking
:func:`limited_key_user` for the user of a key limited to the very record
the route acts on. A key limited to another record, and one with no limit,
are as unknown there as no key at all.

The ``auth_api_keys`` extension keeps the keys. The extension whose records
a key can be limited to names the kind with :func:`register_key_limit`, and
neither needs the other: without ``auth_api_keys`` no key is accepted.
"""

from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request

from zephyrex.lib.ExtensionSlot import ExtensionSlot
from zephyrex.logic.RequestAuth import remember_authentication

# Whether a user may hold a key to a record: (registry, user id, record id).
MayReach = Callable[[Any, str, str], bool]

_kind_registry: Dict[str, MayReach] = {}

# (raw key, "<kind>:<record id>", registry) -> the user a live key limited to
# exactly that record acts as. Filled by the auth_api_keys extension.
resolve_limited_key_slot: ExtensionSlot[[str, str, Any], Optional[str]] = ExtensionSlot(
    "auth_api_keys.resolve_limited_key"
)


def register_key_limit(kind: str, may_reach: MayReach) -> None:
    """Let keys be limited to one record of ``kind``."""
    _kind_registry[kind] = may_reach


def may_limit_to(limit: str, user_id: str, model_registry: Any) -> bool:
    """Whether ``user_id`` may hold a key limited to ``limit``
    (``<kind>:<record id>``): False for a kind nobody registered."""
    kind, _, record_id = limit.partition(":")
    may_reach = _kind_registry.get(kind)
    if may_reach is None or not record_id:
        return False
    return may_reach(model_registry, user_id, record_id)


def limited_key_user(
    request: Request, kind: str, record_id: str, model_registry: Any
) -> str:
    """The user the request's ``X-API-Key`` acts as on this one record, or
    401. The same 401 whatever is wrong with the key. Reads the database:
    call it off the event loop."""
    raw = request.headers.get("X-API-Key")
    resolve = resolve_limited_key_slot.provider
    user_id = (
        resolve(raw, f"{kind}:{record_id}", model_registry)
        if raw and resolve is not None
        else None
    )
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid API key")
    # Not a sign-in: what asks for a recent one refuses this request.
    remember_authentication("api_key", None)
    return user_id

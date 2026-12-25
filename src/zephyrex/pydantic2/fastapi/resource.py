# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import os
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
    Type,
    Union,
)

from fastapi import Depends, Header, HTTPException, Request, Security, status
from fastapi.encoders import jsonable_encoder
from fastapi.params import Depends as DependsParam
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic
from pydantic import BaseModel, ValidationError

from zephyrex.lib.Logging import logger

from .types import AuthType
from .query import get_request_info

if TYPE_CHECKING:
    from zephyrex.pydantic2.manager_contract import ManagerContract as ManagerContract

# The requester a request's auth dependency resolved, kept on that request's
# own state as ``(authorization, registry id, user)``: the manager factory
# resolves the same requester, and before this it called the auth provider a
# second time (a second users read) on every authenticated route.
_AUTHENTICATED = "zephyrex_authenticated"


def _authenticate(
    holder: Optional[Request],
    model_registry: Any,
    authorization: str,
    request: Any,
) -> Any:
    """``get_auth_provider().auth``, once per request and credential."""
    from zephyrex.lib.AuthProvider import get_auth_provider

    state = holder.state if holder is not None else None
    if state is not None:
        memo = getattr(state, _AUTHENTICATED, None)
        if memo is not None and memo[:2] == (authorization, id(model_registry)):
            return memo[2]
    user = get_auth_provider().auth(
        model_registry=model_registry,
        authorization=authorization,
        request=request,
    )
    if state is not None and user is not None:
        setattr(state, _AUTHENTICATED, (authorization, id(model_registry), user))
    return user


def get_auth_dependency(auth_type: AuthType) -> Optional[Any]:
    """Get the authentication dependency based on auth_type."""
    if auth_type == AuthType.JWT:

        def jwt_auth(
            request: Request,
            authorization: str = Header(None),
            x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
        ):
            model_registry = (
                getattr(request.app.state, "model_registry", None) if request else None
            )

            # Support both JWT and API key for JWT endpoints
            if x_api_key:
                return _authenticate(
                    request, model_registry, f"Bearer {x_api_key}", request
                )
            elif authorization:
                return _authenticate(request, model_registry, authorization, request)

            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No authentication provided.",
            )

        return Depends(jwt_auth)

    elif auth_type == AuthType.API_KEY:

        def api_key_auth(
            request: Request,
            authorization: str = Header(None),
            x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
        ):
            if x_api_key:
                # API key provided - authenticate with it
                model_registry = (
                    getattr(request.app.state, "model_registry", None)
                    if request
                    else None
                )
                return _authenticate(
                    request, model_registry, f"Bearer {x_api_key}", request
                )
            elif authorization:
                # JWT provided but API key required - forbidden
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="API key required for this operation",
                )
            else:
                # No auth provided at all - unauthorized
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="No authentication provided.",
                )

        return Depends(api_key_auth)

    elif auth_type == AuthType.BASIC:
        return Security(HTTPBasic())

    else:
        return None


def extract_body_data(
    body: Union[Dict[str, Any], BaseModel, List[Any]],
    resource_name: str,
    resource_name_plural: str,
) -> Union[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Extract data from a request body object.

    Handles different body formats:
    - Pydantic models with nested attributes
    - Plain dictionaries
    - Lists of models
    """
    # Handle list of items
    if isinstance(body, list):
        return [
            extract_body_data(item, resource_name, resource_name_plural)  # type: ignore[misc]
            for item in body
        ]

    # Handle plain dictionary
    if isinstance(body, dict):
        if resource_name in body:
            data = body[resource_name]
            if isinstance(data, list):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Format mismatch: singular key '{resource_name}' cannot contain array data",
                )
            return data  # type: ignore[no-any-return]
        elif resource_name_plural in body:
            data = body[resource_name_plural]
            if not isinstance(data, list):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Format mismatch: plural key '{resource_name_plural}' must contain array data",
                )
            return data
        return body

    # Handle Pydantic model
    if hasattr(body, "__dict__"):
        if hasattr(body, resource_name):
            attr_value = getattr(body, resource_name)
            if hasattr(attr_value, "model_dump"):
                return attr_value.model_dump(exclude_unset=True)  # type: ignore[no-any-return]
            return attr_value  # type: ignore[no-any-return]

        if hasattr(body, resource_name_plural):
            attr_value = getattr(body, resource_name_plural)
            if hasattr(attr_value, "model_dump"):
                return attr_value.model_dump(exclude_unset=True)  # type: ignore[no-any-return]
            return attr_value  # type: ignore[no-any-return]

        # Extract first attribute if no specific attribute found
        attribute_names = list(vars(body).keys())
        if attribute_names:
            actual_name = attribute_names[0]
            if hasattr(body, actual_name):
                attr_value = getattr(body, actual_name)
                if hasattr(attr_value, "model_dump"):
                    return attr_value.model_dump(exclude_unset=True)  # type: ignore[no-any-return]
                return attr_value  # type: ignore[no-any-return]

    return {}


def serialize_for_response(
    data: Union[None, Dict[str, Any], BaseModel, List[Any]],
) -> Union[None, Dict[str, Any], List[Dict[str, Any]]]:
    """Serialize data for FastAPI response models."""
    if data is None:
        return None

    if isinstance(data, list):
        return [serialize_for_response(item) for item in data]  # type: ignore[misc]

    from pydantic import BaseModel

    if isinstance(data, BaseModel):
        try:
            return data.model_dump()
        except Exception as e:
            logger.error(f"Failed to serialize model {type(data).__name__}: {e}")
            if hasattr(data, "dict"):
                return data.dict()
            return str(data)  # type: ignore[return-value]

    return data


class EncodedJSONResponse(JSONResponse):
    """A JSON response for content already made of plain values (dicts
    from ``model_dump()``): ``json.dumps`` writes it in one pass and hands
    only the values JSON has no type for (datetimes, UUIDs, Decimals, sets,
    enums) to ``jsonable_encoder``, so the bytes match
    ``JSONResponse(jsonable_encoder(content))`` without that encoder walking
    every value in Python. A 1000-message list spent a quarter of its
    request there.

    Not for content that may hold SQLAlchemy state (``_sa`` keys, which
    ``jsonable_encoder`` drops) or dicts keyed by non-JSON types; a key
    ``json.dumps`` refuses falls back to the encoder for the whole body."""

    def render(self, content: Any) -> bytes:
        try:
            text = json.dumps(
                content,
                ensure_ascii=False,
                allow_nan=False,
                indent=None,
                separators=(",", ":"),
                default=jsonable_encoder,
            )
        except TypeError:
            return super().render(jsonable_encoder(content))
        return text.encode("utf-8")


# ---------------------------------------------------------------------------
# Item 45 — REST integration helpers for the FieldACL primitive
# ---------------------------------------------------------------------------


def _resolve_has_permission(manager: Any) -> Optional[Callable[[str], bool]]:
    """The field-permission check for the manager's requester
    (``FieldACL.permission_check_for``), which fails closed: a manager
    without a requester (a public route) holds no restricted field. ``None``
    only without a manager at all."""
    if manager is None:
        return None
    from zephyrex.lib.FieldACL import permission_check_for

    requester = getattr(manager, "optional_requester", None)
    if requester is None:
        requester = getattr(manager, "requester", None)
    return permission_check_for(requester)


def _field_acl_applies(manager: Any, model_cls: Optional[Type[BaseModel]]) -> bool:
    """Whether field ACL can change what ``model_cls`` responses carry."""
    from zephyrex.lib.FieldACL import collect_restricted_fields

    return (
        manager is not None
        and model_cls is not None
        and bool(collect_restricted_fields(model_cls))
    )


def _included_model_finder(
    model_cls: Type[BaseModel], model_registry: Any
) -> Callable[[str], Optional[Type[BaseModel]]]:
    """``key -> model`` for the objects an include attaches to a
    ``model_cls`` payload: a ``user``/``*_user`` include, a reverse
    relationship, or a field typed as another model.

    Remembered per committed registry, as the reverse relationships are: a
    bound model is the class every app in the process shares, and which
    includes it has depends on the extensions an app loads."""
    from zephyrex.pydantic2.fastapi.query import _per_committed_registry

    def find(key: str) -> Optional[Type[BaseModel]]:
        return _per_committed_registry(  # type: ignore[no-any-return]
            model_registry,
            "included_model",
            (model_cls, key),
            lambda: _included_model(model_cls, key, model_registry),
        )

    return find


def _included_model(
    model_cls: Type[BaseModel], key: str, model_registry: Any
) -> Optional[Type[BaseModel]]:
    if key == "user" or key.endswith("_user"):
        from zephyrex.logic.BLL_Auth import UserModel

        return UserModel
    from zephyrex.pydantic2.fastapi.query import inverse_relations

    relation = inverse_relations(model_cls, model_registry).get(key)
    if relation is not None:
        return relation[0]
    field = model_cls.model_fields.get(key)
    return _model_in_annotation(field.annotation) if field else None


def _model_in_annotation(annotation: Any) -> Optional[Type[BaseModel]]:
    """The model a field's annotation holds (``TeamModel``,
    ``Optional[TeamModel]``, ``List[TeamModel]``), or None."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in getattr(annotation, "__args__", ()) or ():
        found = _model_in_annotation(arg)
        if found is not None:
            return found
    return None


def apply_field_acl_to_payload(
    payload: Any,
    manager: Any,
    model_cls: Optional[Type[BaseModel]],
    *,
    sentinel_mode: Optional[str] = None,
    cache: Optional[Any] = None,
) -> Any:
    """Item 45 — REST hook that filters disallowed fields from a serialized
    payload using the manager's requester permission resolver.

    Pass through unchanged when the manager has no resolvable
    ``has_permission`` callable so framework-internal callers continue to
    function. The sentinel mode (``omit`` | ``mask``) defaults to the
    deployment-wide ``FIELD_ACL_SENTINEL`` env var, falling back to
    ``omit`` per the FieldACL contract.
    """
    from zephyrex.lib.FieldACL import (
        DEFAULT_SENTINEL_MODE,
        apply_field_acl_to_response,
    )

    has_perm = _resolve_has_permission(manager)
    if has_perm is None or model_cls is None:
        return payload

    mode = sentinel_mode or os.getenv("FIELD_ACL_SENTINEL") or DEFAULT_SENTINEL_MODE
    requester_id = None
    requester = getattr(manager, "requester", None)
    if requester is not None:
        requester_id = getattr(requester, "id", None)
        if requester_id is not None:
            requester_id = id(requester)
    return apply_field_acl_to_response(
        payload,
        model_cls,
        has_perm,
        sentinel_mode=mode,
        cache=cache,
        requester_id=requester_id,
        related_model=_included_model_finder(
            model_cls, getattr(manager, "model_registry", None)
        ),
    )


def validate_field_acl_query(
    manager: Any,
    model_cls: Optional[Type[BaseModel]],
    fields: List[str],
    context: str,
) -> None:
    """Item 45 — reject requests using restricted fields the requester
    cannot access.

    Raises HTTP 403 when the requester references restricted fields in
    sort, filter, or projection clauses. ``context`` is folded into the
    audit-log error message ("sort_by", "filter", "projection") so the
    inference-attack vector is distinguishable in operational dashboards.
    """
    if not fields or model_cls is None:
        return

    from zephyrex.lib.FieldACL import validate_query_field_access

    has_perm = _resolve_has_permission(manager)
    if has_perm is None:
        return

    disallowed = validate_query_field_access(
        model_cls, fields, has_perm, context=context
    )
    if disallowed:
        raise HTTPException(
            status_code=403,
            detail={
                "error": (
                    f"Access denied to restricted fields in {context}: "
                    f"{sorted(disallowed)}"
                ),
                "context": context,
                "fields": sorted(disallowed),
            },
        )


def _populate_user_includes(
    items: List[Dict[str, Any]],
    user_includes: List[str],
    model_registry: Any,
    requester_id: Optional[str],
) -> None:
    """Resolve ``*_user`` / ``user`` include keys in-place to the actual user via
    a single permission-filtered batch fetch (no per-row query). A value that is
    absent or empty (``{}`` from an unloaded relationship) is (re)resolved from
    the sibling ``*_id``; a genuinely-loaded nested object is left untouched. A
    user the requester cannot view resolves to ``None``; without a requester
    (a public route) nothing is resolved."""
    if not user_includes or not items or requester_id is None:
        return
    from zephyrex.lib.AuthProvider import get_auth_provider

    user_mgr = get_auth_provider()(
        requester_id=requester_id, model_registry=model_registry
    )

    needed: List[Any] = []
    seen: set = set()
    for item in items:
        for inc in user_includes:
            id_field = f"{inc}_id"
            if id_field not in item or item.get(inc):
                continue
            uid = item.get(id_field)
            if uid and uid not in seen:
                seen.add(uid)
                needed.append(uid)

    user_map: Dict[str, Any] = {}
    if needed:
        try:
            users = user_mgr.list(filters=[user_mgr.DB.id.in_(needed)])
        except Exception:
            users = []
        for user in users or []:
            uid = (
                user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
            )
            if uid is not None:
                user_map[str(uid)] = serialize_for_response(user)

    for item in items:
        for inc in user_includes:
            id_field = f"{inc}_id"
            if id_field not in item or item.get(inc):
                continue
            uid = item.get(id_field)
            item[inc] = user_map.get(str(uid)) if uid else None


def _populate_reverse_includes(
    items: List[Dict[str, Any]],
    include_selection: List[str],
    model_class: Type[BaseModel],
    model_registry: Any,
    requester_id: Optional[str],
) -> None:
    """Resolve reverse-relationship includes (``invitation?include=invitees``)
    in place: one permission-filtered query per requested relation, children
    grouped onto their parent by the foreign key. A relation named more than
    once, or by both its singular and plural include, is queried once and the
    result shared. Children the requester may not view are absent; without a
    requester (a public route) nothing is resolved."""
    from zephyrex.pydantic2.fastapi.query import inverse_relations

    if requester_id is None:
        return
    relations = inverse_relations(model_class, model_registry)
    parent_ids = [item["id"] for item in items if item.get("id")]
    resolved: Dict[Tuple[Type[BaseModel], str], Dict[Any, List[Dict[str, Any]]]] = {}
    for include_key in dict.fromkeys(include_selection):
        relation = relations.get(include_key)
        if relation is None:
            continue
        child_model, fk_field, is_collection = relation
        by_parent = resolved.get((child_model, fk_field))
        if by_parent is None:
            children: List[Dict[str, Any]] = []
            if parent_ids:
                ChildDB = child_model.DB(model_registry.DB.manager.Base)  # type: ignore[attr-defined]
                children = ChildDB.list(
                    requester_id=requester_id,
                    model_registry=model_registry,
                    filters=[getattr(ChildDB, fk_field).in_(parent_ids)],
                    return_type="dict",
                )
            by_parent = {}
            for child in children:
                by_parent.setdefault(child.get(fk_field), []).append(child)
            resolved[(child_model, fk_field)] = by_parent
        for item in items:
            grouped = by_parent.get(item.get("id"), [])
            item[include_key] = (
                grouped if is_collection else (grouped[0] if grouped else None)
            )


def _populate_includes_on_serialized(
    serialized: Union[Dict[str, Any], List[Dict[str, Any]]],
    include_selection: Optional[List[str]],
    model_registry: Any,
    requester_id: Optional[str] = None,
    model_class: Optional[Type[BaseModel]] = None,
) -> Union[Dict[str, Any], List[Dict[str, Any]]]:
    """Populate requested include navigation properties on already-serialized data.

    ``*_user`` / ``user`` includes are resolved to the actual user through a
    single permission-filtered batch fetch (fixing the empty-``{}`` result and
    avoiding a per-row N+1). Reverse relationships of ``model_class`` are
    batch-loaded the same way. Any other requested include key that is still
    missing gets an empty placeholder (plural -> ``[]``, singular -> ``{}``) so
    the navigation key is always present in the response.
    """
    if not include_selection or serialized is None:
        return serialized

    single = False
    items: List[Dict[str, Any]] = []
    if isinstance(serialized, dict):
        single = True
        items = [serialized]
    elif isinstance(serialized, list):
        items = serialized
    else:
        return serialized

    user_includes = [k for k in include_selection if k == "user" or k.endswith("_user")]
    _populate_user_includes(items, user_includes, model_registry, requester_id)
    if model_class is not None:
        _populate_reverse_includes(
            items, include_selection, model_class, model_registry, requester_id
        )

    for item in items:
        for include_key in include_selection:
            if include_key not in item:
                item[include_key] = [] if include_key.endswith("s") else {}

    return items[0] if single else items


def create_manager_factory(
    manager_class: Type["ManagerContract"],
    model_registry: Any,
    auth_type: AuthType = AuthType.JWT,
) -> Callable:
    """
    Create a factory function for a manager class.

    Args:
        manager_class: The manager class to create a factory for
        model_registry: Model registry instance
        auth_type: The authentication type to use

    Returns:
        Factory function that creates manager instances
    """

    def _normalize_headers(raw_headers: Any) -> Dict[str, str]:
        normalized: Dict[str, str] = {}
        if isinstance(raw_headers, dict):
            items = raw_headers.items()
        elif isinstance(raw_headers, list):
            items = raw_headers  # type: ignore[assignment]
        else:
            items = []  # type: ignore[assignment]

        for key, value in items:
            if isinstance(key, bytes):
                key = key.decode()
            if isinstance(value, (list, tuple)) and value:
                value = value[0]
            if isinstance(value, bytes):
                value = value.decode()
            normalized[str(key).lower()] = value
        return normalized

    def _prepare_request_info(request: Any) -> Optional[Dict[str, Any]]:
        if request is None:
            return None
        if isinstance(request, DependsParam):
            return None
        if isinstance(request, Request):
            return {
                "headers": dict(request.headers),
                "query_params": dict(request.query_params),
                "path_params": dict(request.path_params),
            }
        if isinstance(request, dict):
            return request
        return None

    def factory_function(
        request: Any = Depends(get_request_info),
        http_request: Request = None,  # type: ignore[assignment]
    ) -> Any:
        """Factory function to get manager instance.

        ``http_request`` is the live request (FastAPI injects it): the
        requester its auth dependency resolved is reused from its state."""
        holder: Optional[Request] = None
        if isinstance(http_request, Request):
            holder = http_request
        elif isinstance(request, Request):
            holder = request
        request_info = _prepare_request_info(request)
        requester_id: Optional[str] = None

        if auth_type == AuthType.NONE:
            requester_id = None
        elif request_info:
            from zephyrex.lib.InboundSecurity import (
                resolve_principal_from_api_key,
            )

            headers = _normalize_headers(request_info.get("headers", {}))
            api_key = headers.get("x-api-key")

            principal = resolve_principal_from_api_key(api_key) if api_key else None
            if principal:
                requester_id = principal
            else:
                # Anything else (a JWT, or an issued API key in either
                # header) is resolved by the auth provider.
                auth_header = headers.get("authorization") or (
                    f"Bearer {api_key}" if api_key else None
                )
                if auth_header:
                    user = _authenticate(
                        holder, model_registry, auth_header, request_info
                    )
                    if user and hasattr(user, "id"):
                        requester_id = user.id

        if auth_type != AuthType.NONE and not requester_id:
            raise HTTPException(
                status_code=401, detail="Could not determine requester."
            )

        manager_params: Dict[str, Any] = {"requester_id": requester_id}
        if model_registry is not None:
            manager_params["model_registry"] = model_registry

        try:
            return manager_class(**manager_params)
        except TypeError:
            return manager_class(requester_id=requester_id)

    factory_function.__manager_class__ = manager_class  # type: ignore[attr-defined]
    return factory_function


def _build_links(
    base_path: str,
    entity_id: Optional[str] = None,
    resource_plural: Optional[str] = None,
) -> Dict[str, Any]:
    """Build HATEOAS _links for a resource."""
    links: Dict[str, Any] = {}
    if entity_id:
        links["self"] = {"href": f"{base_path}/{entity_id}"}
        if resource_plural:
            collection_path = base_path
            links["collection"] = {"href": collection_path}
    else:
        links["self"] = {"href": base_path}
    return links


def _error_envelope(
    message: str,
    code: Optional[str] = None,
    errors: Optional[List[Any]] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Build a normalized error detail envelope.

    Every error response uses ``{message, code, errors}`` so clients
    can write a single error handler.
    """
    envelope: Dict[str, Any] = {"message": message}
    if code is not None:
        envelope["code"] = code
    if errors:
        envelope["errors"] = errors
    envelope.update(extra)
    return envelope


# What each integrity rule a write broke answers: (status, message).
_INTEGRITY_ANSWERS: Dict[str, Tuple[int, str]] = {
    "conflict": (status.HTTP_409_CONFLICT, "Conflicts with an existing record"),
    "still_referenced": (
        status.HTTP_409_CONFLICT,
        "Other records still refer to this record",
    ),
    "invalid_reference": (
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "Refers to a record that does not exist",
    ),
    "missing_field": (
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "A required field has no value",
    ),
}


def integrity_response(err: BaseException) -> Optional[HTTPException]:
    """A write the database refused for the caller's data, as the caller's
    error: a unique or primary-key clash 409 ``conflict``, a missing foreign
    row 422 ``invalid_reference``, a NULL in a required column 422
    ``missing_field``, a row still referred to 409 ``still_referenced``;
    naming the columns when the driver does. None for any other error. The
    database's message (the statement, the values) is never passed on."""
    from zephyrex.lib.DbIntegrity import violation_of

    violation = violation_of(err)
    if violation is None or violation.kind not in _INTEGRITY_ANSWERS:
        return None
    code, message = _INTEGRITY_ANSWERS[violation.kind]
    extra: Dict[str, Any] = {"fields": violation.fields} if violation.fields else {}
    return HTTPException(
        status_code=code,
        detail=_error_envelope(message, code=violation.kind, **extra),
    )


def handle_resource_operation_error(err: Exception) -> None:
    """Handle resource operation errors and raise appropriate HTTP exceptions."""
    if isinstance(err, ValidationError):
        try:
            details: Any = err.errors()
            for error in details if isinstance(details, list) else []:
                error.pop("input", None)
                error.pop("ctx", None)
        except TypeError:
            details = [str(err)]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_error_envelope(
                "Validation error", code="validation_error", errors=details
            ),
        )
    elif isinstance(err, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_error_envelope("Validation error", code="validation_error"),
        )
    elif isinstance(err, HTTPException):
        if isinstance(err.detail, str):
            err.detail = _error_envelope(err.detail)  # type: ignore[assignment]
        raise err

    refused = integrity_response(err)
    if refused is not None:
        raise refused

    try:
        from zephyrex.extensions.ExternalErrors import TransientExternalError

        if isinstance(err, TransientExternalError):
            raise HTTPException(
                status_code=502,
                detail=_error_envelope(
                    "Upstream service temporarily unavailable", code="bad_gateway"
                ),
            )
    except ImportError:
        pass

    logger.exception("Unexpected error during operation: %s", err)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=_error_envelope("An unexpected error occurred", code="internal_error"),
    )

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's data, exported (right of access and portability).

Extensions register an exporter for the data they hold about a user
(``register_exporter``), as they register an eraser. ``GET
/v1/privacy/export`` answers the requester's own export; ROOT and SYSTEM may
name any user (``?user_id=``), anyone else naming another user is refused.

The export is the account itself under ``account``, then one section per
exporter of an extension the app loaded. A legal hold changes nothing here:
it keeps data, it does not withhold it from its subject.

Secrets never leave: a model an exporter returns is dumped with its
write-only (``Field(exclude=True)``) fields left out, and a plain dict
loses any key named like one of the registered models' write-only fields.
An exporter that fails is logged and its section says only that it failed,
never why (an exception text can carry internals).

It is a GET, so a plain link downloads it with the session cookie alone: an
attachment (``<app>-data-export-<YYYY-MM-DD>.json``), ``no-store``.

The export is built in the request, rate-limited per user: exporters return
a user's records, not files (a media exporter lists its files, it does not
inline them).
"""

import re
from datetime import datetime, timezone
from typing import Any, Callable, ClassVar, Dict, FrozenSet, List, Optional

from fastapi import HTTPException, Response
from pydantic import BaseModel, Field

from zephyrex.extensions.privacy.BLL_PII import DataExporter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import rate_limit
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin

# The core's own section: the account record.
ACCOUNT = "account"
# An export reads every extension's records about a user: a few an hour.
EXPORT_RATE_LIMIT = "5/hour"
EXPORT_FAILED = "This section could not be exported. Try again later."

# name -> exporter(user_id, model_registry), in registration order.
_EXPORTERS: Dict[str, Callable[[str, Any], Any]] = {}


def register_exporter(name: str, fn: Callable[[str, Any], Any]) -> None:
    """Export extension ``name``'s data about a user, in an app that loaded
    ``name``. ``fn(user_id, model_registry)`` returns the section: a model,
    a list of models, or plain JSON values; read-only."""
    if not callable(fn):
        raise TypeError(f"exporter fn must be callable, got {type(fn).__name__}")
    if name == ACCOUNT:
        raise ValueError(f"{ACCOUNT!r} is the account's own section")
    _EXPORTERS[name] = fn


def registered_exporters() -> Dict[str, Callable[[str, Any], Any]]:
    """Every registered exporter, by name (process-wide)."""
    return dict(_EXPORTERS)


def secret_field_names(model_registry: Any) -> FrozenSet[str]:
    """The names of every write-only (``Field(exclude=True)``) field of the
    app's models: never a key in an export."""
    names = set()
    for model in getattr(model_registry, "bound_models", None) or []:
        for name, info in (getattr(model, "model_fields", None) or {}).items():
            if getattr(info, "exclude", None) is True:
                names.add(name)
    return frozenset(names)


def portable(value: Any, secrets: FrozenSet[str]) -> Any:
    """``value`` as JSON values, its secrets left out."""
    if isinstance(value, BaseModel):
        return portable(value.model_dump(mode="json"), secrets)
    if isinstance(value, dict):
        return {
            str(key): portable(item, secrets)
            for key, item in value.items()
            if str(key) not in secrets
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [portable(item, secrets) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def account_of(user_id: str, model_registry: Any) -> Optional[Any]:
    """The live account ``user_id``, or None."""
    from zephyrex.logic.BLL_Auth.user import UserModel

    UserDB = UserModel.DB(model_registry.DB.manager.Base)
    rows = UserDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        # Read as ROOT, which sees soft-deleted rows: a deleted account has
        # nothing to export.
        filters=[UserDB.id == user_id, UserDB.deleted_at.is_(None)],
        return_type="dto",
        override_dto=UserModel,
    )
    return rows[0] if rows else None


def export_user(user_id: str, model_registry: Any) -> Optional[Dict[str, Any]]:
    """``user_id``'s data, section by section; None when there is no such
    live account."""
    account = account_of(user_id, model_registry)
    if account is None:
        return None
    loaded = model_registry.loaded_extension_names()
    exporter = DataExporter()
    for name, fn in _EXPORTERS.items():
        if name in loaded:
            exporter.register_extension_exporter(name, _bound(name, fn, model_registry))
    secrets = secret_field_names(model_registry)
    sections: Dict[str, Any] = {ACCOUNT: account}
    sections.update(exporter.export_user(user_id))
    return {name: portable(section, secrets) for name, section in sections.items()}


def _bound(
    name: str, fn: Callable[[str, Any], Any], model_registry: Any
) -> Callable[[str], Any]:
    """``fn`` for one app; a failure is logged, its section saying only that
    it failed."""

    def export(user_id: str) -> Any:
        try:
            return fn(user_id, model_registry)
        except Exception:
            logger.exception("Export of %s failed in %s", user_id, name)
            raise RuntimeError(EXPORT_FAILED) from None

    return export


def export_filename(moment: datetime) -> str:
    """``<app>-data-export-<YYYY-MM-DD>.json``, the app's name reduced to
    characters safe in a header and a file name."""
    app = re.sub(r"[^A-Za-z0-9._-]+", "-", str(env("APP_NAME") or "")).strip("-.")
    return f"{app or 'zephyrex'}-data-export-{moment.date().isoformat()}.json"


class UserExport(BaseModel):
    user_id: str
    exported_at: datetime
    sections: Dict[str, Any] = Field(
        ...,
        description=f"Section name ({ACCOUNT!r}, then each extension's) -> its data",
    )


class PrivacyExportManager(AbstractBLLManager, RouterMixin):
    """Custom routes only: an export keeps no table."""

    prefix: ClassVar[Optional[str]] = "/v1/privacy"
    tags: ClassVar[Optional[List[str]]] = ["Privacy"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List]] = []

    @custom_route(
        method="GET",
        path="/export",
        output_model=UserExport,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        openapi_tags=("Privacy",),
        summary="Everything held about the requester (ROOT/SYSTEM: any user_id)",
    )
    @rate_limit(EXPORT_RATE_LIMIT, scope="user")
    def export_route(
        self, response: Response, user_id: Optional[str] = None
    ) -> UserExport:
        """A GET, so a plain link downloads it with the session cookie alone
        (no CSRF header): saved as a file, and never cached."""
        me = str(self.requester.id)
        target = user_id or me
        if target != me and not server_side(me):
            raise HTTPException(
                status_code=403, detail="You may export only your own data"
            )
        sections = export_user(target, self.model_registry)
        if sections is None:
            raise HTTPException(status_code=404, detail="No such account")
        now = datetime.now(timezone.utc)
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{export_filename(now)}"'
        )
        response.headers["Cache-Control"] = "no-store"
        return UserExport(user_id=target, exported_at=now, sections=sections)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's data, exported (right of access and portability): the exporters
and the export. The route is ``BLL_Export``.

Extensions register an exporter for the data they hold about a user
(``register_exporter``), as they register an eraser (``Erasure``): every
extension with an eraser has an exporter, since what is erased on deletion
is exactly the user's personal data (``missing_exporters``).

The export is the account itself under ``account``, then one section per
exporter of an extension the app loaded. A legal hold changes nothing here:
it keeps data, it does not withhold it from its subject.

Secrets never leave: a model an exporter returns is dumped with its
write-only (``Field(exclude=True)``) fields left out, and a plain dict
loses any key named like one of the registered models' write-only fields.
An exporter that fails is logged and its section says only that it failed,
never why (an exception text can carry internals).
"""

from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, Iterable, Optional

from pydantic import BaseModel

from zephyrex.extensions.privacy.BLL_PII import DataExporter
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

# The core's own section: the account record.
ACCOUNT = "account"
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
    """``value`` as JSON values, its secrets left out.

    A model says for itself which of its fields are secret: its write-only
    (``exclude=True``) fields never leave its dump, and its other fields
    are kept whatever their names (a model's ``token`` is not secret
    because another model's is). ``secrets``, the app's write-only names,
    is the fallback for what has no model: a plain dict, at any depth,
    including inside a model's field. It used to apply to a model's own
    fields too, dropping a plain field that shared a secret's name."""
    if isinstance(value, BaseModel):
        return {
            str(key): portable(item, secrets)
            for key, item in value.model_dump(mode="json").items()
        }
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
        # A deleted account has nothing to export (ROOT's reads are live;
        # the filter is kept as a guard).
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


def missing_exporters(erasers: Iterable[str]) -> FrozenSet[str]:
    """The extensions among ``erasers`` (by name) with no exporter: their
    users' data is erased but cannot be exported. Sign-in records (an
    eraser that ``signs_out``) count too."""
    return frozenset(name for name in erasers if name not in _EXPORTERS)

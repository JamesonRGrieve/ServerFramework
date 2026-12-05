# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model's reference to another model becomes a foreign key, required or optional alike."""

from pydantic import BaseModel as PydanticBaseModel, Field
from sqlalchemy.orm import declarative_base

from zephyrex.logic.AbstractLogicManager import ApplicationModel, ModelMeta
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.pydantic2.sqlalchemy import create_sqlalchemy_model


class ShelfFkProbeModel(ApplicationModel, metaclass=ModelMeta):
    name: str


class BookFkProbeModel(
    ApplicationModel, ShelfFkProbeModel.Reference, metaclass=ModelMeta
):
    title: str


class NoteFkProbeModel(
    ApplicationModel, ShelfFkProbeModel.Reference.Optional, metaclass=ModelMeta
):
    text: str


def _column(model: type, name: str):
    built = create_sqlalchemy_model(
        model, ModelRegistry(), base_model=declarative_base()
    )
    return built.__table__.columns[name]


def test_a_required_reference_is_a_foreign_key_that_may_not_be_null() -> None:
    column = _column(BookFkProbeModel, "shelf_fk_probe_id")
    assert {fk.target_fullname for fk in column.foreign_keys} == {"shelf_fk_probes.id"}
    assert column.nullable is False


def test_an_optional_reference_is_a_foreign_key_that_may_be_null() -> None:
    column = _column(NoteFkProbeModel, "shelf_fk_probe_id")
    assert {fk.target_fullname for fk in column.foreign_keys} == {"shelf_fk_probes.id"}
    assert column.nullable is True


class TagFkProbeModel(ApplicationModel, metaclass=ModelMeta):
    shelf_fk_probe_id: str = Field(json_schema_extra={"index": False})


def test_a_reference_is_indexed() -> None:
    # Every list(<name>_id=...) and get-by-reference reads it: without an
    # index each one scanned the table (Zephyrex RPG, 2026-12-03).
    assert _column(BookFkProbeModel, "shelf_fk_probe_id").index is True
    assert _column(NoteFkProbeModel, "shelf_fk_probe_id").index is True


def test_a_reference_can_opt_out_of_its_index() -> None:
    assert not _column(TagFkProbeModel, "shelf_fk_probe_id").index


# ``owner_shelf_seg_probe_id`` names no model of its own, so it reaches the
# shelf table through its tail (as ``owner_user_id`` reaches users).
class ShelfSegProbeModel(ApplicationModel, metaclass=ModelMeta):
    name: str


class OwnerShelfSegProbeModel(ApplicationModel, metaclass=ModelMeta):
    name: str


class OwnedSegProbeReferenceModel(PydanticBaseModel):
    owner_shelf_seg_probe_id: str


class CrateSegProbeModel(
    ApplicationModel, OwnedSegProbeReferenceModel, metaclass=ModelMeta
):
    label: str


def _target(registry: ModelRegistry) -> set:
    built = create_sqlalchemy_model(
        CrateSegProbeModel, registry, base_model=declarative_base()
    )
    column = built.__table__.columns["owner_shelf_seg_probe_id"]
    return {fk.target_fullname for fk in column.foreign_keys}


def test_a_reference_resolves_among_the_registrys_models_only() -> None:
    # ``OwnerShelfSegProbeModel`` is defined in this module but not bound to
    # the registry being built. The lookup used to search every loaded
    # module, so any same-named class anywhere in the process (another app's
    # extension, a test module) redirected the foreign key to a table this
    # app does not have, depending on what happened to be imported.
    registry = ModelRegistry()
    registry.bind(ShelfSegProbeModel)
    assert _target(registry) == {"shelf_seg_probes.id"}


def test_a_bound_model_named_for_the_whole_reference_wins_over_its_tail() -> None:
    registry = ModelRegistry()
    registry.bind(ShelfSegProbeModel)
    registry.bind(OwnerShelfSegProbeModel)
    assert _target(registry) == {"owner_shelf_seg_probes.id"}


# -- a reference whose type hint does not resolve -----------------------------
# Collecting references read each base's hints inside ``except Exception:
# pass``, so a base whose hints did not resolve lost its reference fields,
# and their foreign keys, without a word.


class _UnresolvableReferenceBase:
    __annotations__ = {"crate_fk_probe_id": "MissingCrateIdType"}


class _UnresolvablePlainBase:
    __annotations__ = {"label": "MissingLabelType"}


def test_an_unresolvable_reference_hint_fails_the_build_naming_it() -> None:
    import pytest

    from zephyrex.pydantic2.sqlalchemy.builder import _reference_hints

    with pytest.raises(TypeError) as raised:
        _reference_hints(BookFkProbeModel, _UnresolvableReferenceBase)
    message = str(raised.value)
    assert "BookFkProbeModel" in message
    assert "_UnresolvableReferenceBase" in message
    assert "crate_fk_probe_id" in message


def test_an_unresolvable_hint_with_no_reference_is_a_named_warning(
    monkeypatch,
) -> None:
    from zephyrex.pydantic2.sqlalchemy import builder

    warnings = []
    monkeypatch.setattr(
        builder.logger, "warning", lambda *args, **kwargs: warnings.append(args)
    )
    assert builder._reference_hints(BookFkProbeModel, _UnresolvablePlainBase) == {}
    assert len(warnings) == 1
    assert "BookFkProbeModel" in warnings[0] and any(
        "_UnresolvablePlainBase" in str(arg) for arg in warnings[0]
    )


def test_resolvable_hints_are_returned_as_they_were() -> None:
    from typing import get_type_hints

    from zephyrex.pydantic2.sqlalchemy.builder import _reference_hints

    holder = ShelfFkProbeModel.Reference.ID
    assert _reference_hints(BookFkProbeModel, holder) == get_type_hints(holder)


# -- a reference whose target is not known ------------------------------------
# With no bound model to name its table, the builder named one after the
# field (``created_by_user_id`` -> ``created_by_users``): a foreign key to a
# table that does not exist, which failed every create_all on the base.
# ``UserModel.DB(declarative_base())`` (StaticPermissions does this) builds
# against a fresh, empty registry and hit exactly that.


def test_an_unknown_reference_target_gets_no_invented_foreign_key() -> None:
    built = create_sqlalchemy_model(
        CrateSegProbeModel, ModelRegistry(), base_model=declarative_base()
    )
    column = built.__table__.columns["owner_shelf_seg_probe_id"]
    assert not column.foreign_keys
    assert "target unresolved" in (column.comment or "")


def test_a_model_on_a_bare_base_references_its_own_table() -> None:
    from sqlalchemy import create_engine

    from zephyrex.logic.BLL_Auth.user import UserModel

    base = declarative_base()
    users = UserModel.DB(base)
    targets = {
        fk.target_fullname
        for fk in users.__table__.columns["created_by_user_id"].foreign_keys
    }
    assert targets == {"users.id"}

    engine = create_engine("sqlite://")
    try:
        base.metadata.create_all(engine)  # raised NoReferencedTableError
    finally:
        engine.dispose()

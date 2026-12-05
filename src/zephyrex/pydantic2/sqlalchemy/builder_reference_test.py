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

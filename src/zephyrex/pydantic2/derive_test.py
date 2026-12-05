# SPDX-License-Identifier: AGPL-3.0-or-later
"""``derive_update`` makes the Update schema a hand-written one would be."""

from typing import Optional

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from zephyrex.extensions.gifts.BLL_Gifts import GiftModel
from zephyrex.extensions.health.BLL_Health import HealthMealModel
from zephyrex.extensions.radius_consumer.BLL_RADIUSConsumer import RadiusServerModel
from zephyrex.pydantic2.derive import derive_update


def _schema(model) -> dict:
    schema: dict = model.model_json_schema()
    schema.pop("title", None)
    return schema


@pytest.mark.parametrize(
    "model",
    [GiftModel, HealthMealModel, RadiusServerModel],
    ids=lambda model: model.__name__,
)
def test_the_derived_schema_is_the_hand_written_one(model):
    assert _schema(derive_update(model.Create)) == _schema(model.Update)


def test_every_derived_field_is_optional():
    update = derive_update(HealthMealModel.Create)
    assert update().model_dump(exclude_unset=True) == {}
    assert all(not field.is_required() for field in update.model_fields.values())


def test_constraints_still_hold():
    update = derive_update(HealthMealModel.Create)
    assert update(calories=5).calories == 5
    with pytest.raises(ValidationError):
        update(calories=-1)
    with pytest.raises(ValidationError):
        update(food="")


def test_field_validators_still_fire():
    # GiftModel.Create checks its url with checked_link; so must the update.
    update = derive_update(GiftModel.Create)
    with pytest.raises(ValidationError) as hand_written:
        GiftModel.Update(url="javascript:alert(1)")
    with pytest.raises(ValidationError) as derived:
        update(url="javascript:alert(1)")
    assert [e["loc"] for e in derived.value.errors()] == [
        e["loc"] for e in hand_written.value.errors()
    ]
    assert update(url=None).url is None


class _Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., max_length=5, description="the name")
    owner_id: str
    note: Optional[str] = None

    @field_validator("name", "owner_id")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


def test_exclude_leaves_a_field_out():
    update = derive_update(_Probe, exclude=("owner_id",))
    assert set(update.model_fields) == {"name", "note"}
    # The model's extra="forbid" is kept: an excluded field is refused.
    with pytest.raises(ValidationError):
        update(owner_id="someone else")


def test_a_validator_keeps_its_remaining_fields():
    update = derive_update(_Probe, exclude=("owner_id",))
    assert update(name="abc").name == "ABC"


def test_field_settings_are_kept():
    field = derive_update(_Probe).model_fields["name"]
    assert field.description == "the name"
    assert field.default is None
    with pytest.raises(ValidationError):
        derive_update(_Probe)(name="toolong")


def test_excluding_an_unknown_field_is_an_error():
    with pytest.raises(ValueError, match="owner"):
        derive_update(_Probe, exclude=("owner",))


def test_the_create_schema_is_untouched():
    before = _Probe.model_json_schema()
    derive_update(_Probe, exclude=("owner_id",))
    assert _Probe.model_json_schema() == before

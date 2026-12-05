# SPDX-License-Identifier: AGPL-3.0-or-later
"""Derive a model's ``Update`` schema from its ``Create``.

Most hand-written ``Update`` classes restate ``Create`` field by field with
every field optional, and drift from it when one side changes::

    class GiftModel(ApplicationModel, metaclass=ModelMeta):
        class Create(BaseModel):
            title: str = Field(..., min_length=1, max_length=MAX_TEXT)
            url: Optional[str] = Field(None, max_length=MAX_URL)

            @field_validator("url")
            @classmethod
            def _url(cls, value): ...

        Update = derive_update(Create)

Opt-in only: a model without ``Update`` gets no update surface (see
``serves_updates``); nothing is derived for it implicitly.
"""

from typing import Annotated, Any, Dict, Iterable, Optional, Type

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator

# The FieldInfo attributes an update field keeps from its create field. The
# default (and default_factory) are not among them: every update field
# defaults to None, so an update names only what it changes. Constraints
# (min_length, ge, pattern, ...) live in ``metadata`` and are kept too.
_KEPT = (
    "alias",
    "validation_alias",
    "serialization_alias",
    "title",
    "description",
    "examples",
    "json_schema_extra",
    "discriminator",
    "deprecated",
    "exclude",
)


def derive_update(
    create: Type[BaseModel],
    exclude: Iterable[str] = (),
    *,
    name: str = "Update",
) -> Type[BaseModel]:
    """An ``Update`` model for ``create``: each of its fields, less
    ``exclude``, made optional with default None, keeping its constraints,
    description and other field settings, its ``field_validator`` s (on the
    fields that remain) and the model's config.

    Model validators are not carried over: they judge a whole record, and an
    update names only part of one. Naming a field that ``create`` lacks in
    ``exclude`` is an error (a typo would otherwise leave it updatable).
    """
    excluded = set(exclude)
    unknown = excluded - set(create.model_fields)
    if unknown:
        raise ValueError(
            f"{create.__qualname__} has no field(s) {sorted(unknown)} to exclude"
        )

    # Any: create_model types each definition as a TypeForm, which a runtime
    # (annotation, FieldInfo) pair cannot be spelled as.
    fields: Dict[str, Any] = {}
    for field_name, info in create.model_fields.items():
        if field_name in excluded:
            continue
        annotation: Any = Optional[info.annotation]
        if info.metadata:
            annotation = Annotated[(annotation, *info.metadata)]
        kept = {
            attribute: getattr(info, attribute)
            for attribute in _KEPT
            if getattr(info, attribute) is not None
        }
        fields[field_name] = (annotation, Field(None, **kept))

    validators: Dict[str, Any] = {}
    for decorator in create.__pydantic_decorators__.field_validators.values():
        names = tuple(f for f in decorator.info.fields if f not in excluded)
        if not names:
            continue
        function = getattr(decorator.func, "__func__", decorator.func)
        validators[decorator.cls_var_name] = field_validator(
            *names, mode=decorator.info.mode, check_fields=False
        )(function)

    return create_model(
        name,
        __config__=ConfigDict(**create.model_config),
        __module__=create.__module__,
        __validators__=validators,
        **fields,
    )

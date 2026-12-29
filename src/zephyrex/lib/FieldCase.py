# SPDX-License-Identifier: AGPL-3.0-or-later
"""A response's field names in the case its reader asks for
(ServerFrameworkOld #31).

``Accept: application/json; case=camel`` answers ``firstName`` where the
default (``snake``) answers ``first_name``; also ``pascal``, ``kebab`` and
``scream``. Request bodies and query parameters keep the framework's names.

Only names are renamed, never data: a mapping's keys (a run's inputs, a
settings object, records by id) are whatever someone stored. The route's
response model says which is which, so the body is walked beside it
(:func:`renamed`). Where no model describes a part of the body (an error, a
route without one), every key written like a field name is taken for one.
"""

import collections.abc
import re
import types
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
    Union,
    get_args,
    get_origin,
)

from pydantic import BaseModel, RootModel

DEFAULT_CASE = "snake"
# What a field's name looks like: an id, a header or a path as a key is data.
_FIELD_NAME = re.compile(r"_*[a-z][a-z0-9]*(?:_[a-z0-9]+)*")


def _camel(words: List[str]) -> str:
    return words[0] + "".join(word.capitalize() for word in words[1:])


_CASES: Dict[str, Callable[[List[str]], str]] = {
    "camel": _camel,
    "pascal": lambda words: "".join(word.capitalize() for word in words),
    "kebab": "-".join,
    "scream": lambda words: "_".join(words).upper(),
}
CASES = (DEFAULT_CASE, *_CASES)

# What a part of the body may be, as the annotations that describe it.
# None: nothing describes it.
Hints = Optional[Tuple[Any, ...]]


def in_case(name: str, case: str) -> str:
    """``name`` in ``case``; anything not written like a field's name as it
    is. Leading underscores stay (``_links``)."""
    if case == DEFAULT_CASE or not _FIELD_NAME.fullmatch(name):
        return name
    bare = name.lstrip("_")
    return name[: len(name) - len(bare)] + _CASES[case](bare.split("_"))


def _options(hint: Any) -> List[Any]:
    """The alternatives an annotation allows, unwrapped."""
    origin = get_origin(hint)
    if origin is Annotated:
        return _options(get_args(hint)[0])
    if origin in (Union, types.UnionType):
        return [option for arg in get_args(hint) for option in _options(arg)]
    if isinstance(hint, type) and issubclass(hint, RootModel):
        return _options(hint.model_fields["root"].annotation)
    return [hint]


def _is_model(option: Any) -> bool:
    return isinstance(option, type) and issubclass(option, BaseModel)


def _container(option: Any) -> Any:
    origin = get_origin(option) or option
    return origin if isinstance(origin, type) else None


def _items(options: List[Any]) -> Tuple[Any, ...]:
    """What the lists among ``options`` hold."""
    held: List[Any] = []
    for option in options:
        origin = _container(option)
        if origin is None or not issubclass(origin, collections.abc.Iterable):
            continue
        if issubclass(origin, (str, bytes, collections.abc.Mapping, BaseModel)):
            continue
        held.extend(arg for arg in get_args(option) if arg is not Ellipsis)
    return tuple(held)


def _fields(models: List[Any]) -> Dict[str, List[Any]]:
    """Each field the models answer with, by the names it may go out under."""
    found: Dict[str, List[Any]] = {}
    for model in models:
        for name, field in model.model_fields.items():
            for sent_as in {name, field.serialization_alias or field.alias or name}:
                found.setdefault(sent_as, []).append(field.annotation)
        for name, computed in model.model_computed_fields.items():
            found.setdefault(name, []).append(computed.return_type)
    return found


def renamed(value: Any, case: str, hints: Hints = None) -> Any:
    """``value`` (parsed JSON) with its field names in ``case``, as ``hints``
    describe it."""
    if isinstance(value, list):
        if hints is None:
            return [renamed(item, case) for item in value]
        held = _items([o for hint in hints for o in _options(hint)])
        return [renamed(item, case, held) for item in value]
    if not isinstance(value, dict):
        return value
    if hints is None:
        return _with_names(value, case, {}, False)
    options = [option for hint in hints for option in _options(hint)]
    models = [option for option in options if _is_model(option)]
    fields = _fields(models)
    if models and (len(models) == len(options) or fields.keys() & value.keys()):
        # A model that takes any field holds the others as data.
        open_ended = any(m.model_config.get("extra") == "allow" for m in models)
        return _with_names(value, case, fields, open_ended)
    # A mapping's keys are data; its values may still be described.
    values = tuple(
        get_args(option)[1]
        for option in options
        if _container(option) is not None
        and issubclass(_container(option), collections.abc.Mapping)
        and len(get_args(option)) == 2
    )
    return {key: renamed(item, case, values) for key, item in value.items()}


def _with_names(
    value: Dict[str, Any], case: str, fields: Dict[str, List[Any]], open_ended: bool
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, item in value.items():
        if open_ended and key not in fields:
            result[key] = item
            continue
        name = in_case(key, case)
        if name != key and (name in value or name in result):
            name = key  # two fields would share it: this one keeps its own
        described = fields.get(key)
        result[name] = renamed(item, case, tuple(described) if described else None)
    return result

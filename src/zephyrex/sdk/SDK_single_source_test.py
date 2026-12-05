# SPDX-License-Identifier: AGPL-3.0-or-later
"""One derivation of a resource's names and endpoint for every SDK
(2026-12-04, B6). The Python generator derived them itself and the shared
IR (``SDKModel``) imported its private helpers, so the two could drift.
``SDKModel.describe_manager`` is now the one derivation; the generator
renders from it."""

from __future__ import annotations

import ast
import inspect
from typing import ClassVar, Optional

import pytest

from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.sdk import SDKGenerator, SDKModel
from zephyrex.sdk.SDKGenerator import _path_for, generate_sdk_handler_for
from zephyrex.sdk.SDKModel import describe_manager, extract_resources


class SingleSourceWidgetManager(RouterMixin):
    pass


class SingleSourcePrefixedManager(RouterMixin):
    prefix = "/v1/custom-thing/"


class SingleSourceV2Manager(RouterMixin):
    version: ClassVar[str] = "v2beta"
    deprecated_in: ClassVar[Optional[str]] = "2026-01-01"


class _SingleSourceUnderscoreManager(RouterMixin):
    pass


MANAGERS = [
    SingleSourceWidgetManager,
    SingleSourcePrefixedManager,
    SingleSourceV2Manager,
    _SingleSourceUnderscoreManager,
]


def _imported_modules(module) -> set:
    tree = ast.parse(inspect.getsource(module))
    return {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }


def test_the_ir_does_not_depend_on_the_python_generator():
    assert "zephyrex.sdk.SDKGenerator" not in _imported_modules(SDKModel)


def test_the_generator_derives_nothing_itself():
    """The naming helpers are defined once, in SDKModel."""
    for name in (
        "_resource_name_for",
        "_resource_name_plural_for",
        "_endpoint_for",
        "_iter_manager_classes",
    ):
        assert name not in {
            n.name
            for n in ast.walk(ast.parse(inspect.getsource(SDKGenerator)))
            if isinstance(n, ast.FunctionDef)
        }, name


@pytest.mark.parametrize("manager", MANAGERS, ids=lambda m: m.__name__)
def test_the_python_handler_renders_the_described_resource(manager):
    resource = describe_manager(manager)
    source = generate_sdk_handler_for(manager)
    assert f'name="{resource.name}"' in source
    assert f'name_plural="{resource.name_plural}"' in source
    assert f'endpoint="{resource.endpoint}"' in source
    assert resource.manager_qualname in source


def test_described_fields():
    widget = describe_manager(SingleSourceWidgetManager)
    assert widget.endpoint == f"/v1/{widget.name}"
    assert widget.version == "v1"
    assert describe_manager(SingleSourcePrefixedManager).endpoint == (
        "/v1/custom-thing"
    )
    v2 = describe_manager(SingleSourceV2Manager)
    assert v2.version == "v2beta"
    assert v2.deprecated_in == "2026-01-01"
    assert v2.endpoint.startswith("/v2beta/")
    assert not describe_manager(_SingleSourceUnderscoreManager).name.startswith("_")


def test_extract_resources_is_describe_over_the_registry():
    assert extract_resources(MANAGERS) == [
        describe_manager(m)
        for m in sorted(MANAGERS, key=lambda c: (c.__module__, c.__qualname__))
    ]


def test_non_managers_are_refused_and_skipped(tmp_path):
    class NotAManager:
        pass

    with pytest.raises(TypeError):
        generate_sdk_handler_for(NotAManager)
    assert extract_resources([NotAManager, SingleSourceWidgetManager]) == [
        describe_manager(SingleSourceWidgetManager)
    ]


def test_file_names_follow_the_description(tmp_path):
    path = _path_for(SingleSourceV2Manager, tmp_path)
    assert path.name.endswith("V2BetaSDK_generated.py")

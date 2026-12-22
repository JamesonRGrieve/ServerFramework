# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenAPI examples are made when the document is first built, not at boot.

Generating them imports faker and walks every model's fields; doing it while
routes were registered cost each boot about 1.8 s for a document most
processes never serve."""

import json
import os
import subprocess
import sys
from typing import Any, List

import pytest
from fastapi import FastAPI

from zephyrex.pydantic2.fastapi import ExampleGenerator, create_router_from_manager
from zephyrex.pydantic2.fastapi.Pydantic2FastAPI_test import (
    TestManager,
    TestModelRegistry,
)


def _examples_in(obj: Any) -> List[Any]:
    found: List[Any] = []
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key == "example":
                found.append(val)
            found += _examples_in(val)
    elif isinstance(obj, list):
        for val in obj:
            found += _examples_in(val)
    return found


def test_examples_are_made_at_the_first_document_not_at_registration(monkeypatch):
    calls: List[str] = []
    real = ExampleGenerator.generate_operation_examples

    def counted(network_model_cls, resource_name):
        calls.append(resource_name)
        return real(network_model_cls, resource_name)

    monkeypatch.setattr(
        ExampleGenerator, "generate_operation_examples", staticmethod(counted)
    )
    ExampleGenerator.clear_cache()

    app = FastAPI()
    app.include_router(create_router_from_manager(TestManager, TestModelRegistry()))
    assert calls == [], "examples were generated while routes were registered"

    schema = app.openapi()
    # One resource, generated once for all of its routes.
    assert calls == ["test"]
    examples = _examples_in(schema["paths"])
    assert examples, "the OpenAPI document carries no examples"
    flat = json.dumps(examples)
    assert '"name"' in flat and '"value"' in flat

    # A second document (another app over the same resource) reuses them.
    other = FastAPI()
    other.include_router(create_router_from_manager(TestManager, TestModelRegistry()))
    other.openapi()
    assert calls == ["test"]
    ExampleGenerator.clear_cache()


# The per-test hang guard (300 s) must sit above the probe's own limit,
# or a probe slowed by a loaded runner is failed as a hang before its
# timeout can speak (zxs-full-17).
_BOOT_TIMEOUT_SECONDS = 300


@pytest.mark.timeout(_BOOT_TIMEOUT_SECONDS + 60)
def test_building_the_app_imports_no_faker_and_the_document_has_examples():
    """In a fresh interpreter: a whole app boots without importing faker;
    its /openapi.json then carries generated examples (importing faker)."""
    script = (
        "import json, sys, traceback\n"
        "class _Watch:\n"
        "    first = None\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'faker' and _Watch.first is None:\n"
        "            _Watch.first = ''.join(traceback.format_stack(limit=25))\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Watch())\n"
        "from zephyrex.pydantic2.sqlalchemy import prepare_test_registry\n"
        "prepare_test_registry()\n"
        "from fastapi.testclient import TestClient\n"
        "from zephyrex.app import instance\n"
        f"app = instance(db_prefix='nofaker{os.getpid()}', extensions='')\n"
        "booted = 'faker' in sys.modules\n"
        "if booted:\n"
        "    sys.stderr.write(_Watch.first or '')\n"
        "doc = TestClient(app).get('/openapi.json')\n"
        "def found(o):\n"
        "    if isinstance(o, dict):\n"
        "        return [v for k, v in o.items() if k == 'example'] + [x for v in o.values() for x in found(v)]\n"
        "    if isinstance(o, list):\n"
        "        return [x for v in o for x in found(v)]\n"
        "    return []\n"
        "examples = [e for e in found(doc.json().get('paths', {})) if e]\n"
        "print(json.dumps({'faker_at_boot': booted, 'status': doc.status_code,\n"
        "                  'examples': len(examples),\n"
        "                  'faker_after_document': 'faker' in sys.modules}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=_BOOT_TIMEOUT_SECONDS,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["faker_at_boot"] is False, done.stderr[-4000:]
    assert result["status"] == 200
    assert result["examples"] > 0
    assert result["faker_after_document"] is True

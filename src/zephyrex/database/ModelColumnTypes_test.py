# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every extension's models build with a mapped column type for each field.

A field whose type has no column mapping falls through to String
(``builder.FELL_THROUGH``): a ``date`` did, and PostgreSQL refused every
write of one against the DATE its migration made. Each extension is booted
alone, its models built at boot, and none may fall through.
"""

from pathlib import Path
from typing import Any, List

import pytest

from zephyrex.pydantic2.sqlalchemy import builder
from zephyrex.testing import fixtures
from zephyrex.testing.apps import boot

EXTENSIONS_DIR = Path(__file__).resolve().parents[1] / "extensions"
EXTENSIONS = sorted(
    p.parent.name
    for p in EXTENSIONS_DIR.glob("*/manifest.toml")
    if not p.parent.name.startswith("_")
)


def test_the_extensions_are_found() -> None:
    assert len(EXTENSIONS) > 50, EXTENSIONS


@pytest.mark.parametrize("extension", EXTENSIONS)
def test_no_field_falls_through_to_string(
    extension: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: List[Any] = []
    monkeypatch.setattr(builder, "FELL_THROUGH", found)
    app = boot(extension, tmp_path, "coltypes")
    try:
        tables = app.state.model_registry.DB.manager.Base.metadata.tables
        assert tables, f"{extension} built no tables"
    finally:
        fixtures.dispose_test_app(app)
    assert found == [], f"{extension}: (model, field, type) with no column type"

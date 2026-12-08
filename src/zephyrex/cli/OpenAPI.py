# SPDX-License-Identifier: AGPL-3.0-or-later
"""``zephyrex openapi``: the full OpenAPI document, deterministically.

The app is booted with every in-framework extension, on SQLite files in a
temporary directory, with no seeding, no migrations and no Valkey, so it
reaches no network and leaves nothing behind. The document is written as
JSON with sorted keys and a two-space indent, ending in a newline, with no
``servers`` entry: two runs at the same commit are byte-identical, so a
client can diff its schemas against the one published for a commit.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

EXTENSIONS_DIR = Path(__file__).resolve().parents[1] / "extensions"


def every_extension() -> List[str]:
    """Every in-framework extension, by name, sorted."""
    return sorted(
        entry.name
        for entry in EXTENSIONS_DIR.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(("_", "."))
        and any(entry.glob("EXT_*.py"))
    )


def openapi_document() -> Dict[str, Any]:
    """The OpenAPI document of an app with every in-framework extension."""
    from zephyrex.app import environment_overrides, instance

    # Read once at boot, as ``zephyrex``'s admin commands do.
    os.environ["RUN_MIGRATIONS"] = "false"
    with tempfile.TemporaryDirectory(prefix="zephyrex-openapi-") as databases:
        overrides = {
            "DATABASE_TYPE": "sqlite",
            "DATABASE_PATH": databases,
            "DATABASE_NAME": "openapi",
            "SEED_DATA": "false",
            "VALKEY_URI": "",
        }
        with environment_overrides(overrides):
            app = instance(extensions=",".join(every_extension()))
            try:
                document: Dict[str, Any] = app.openapi()
            finally:
                # Close its SQLite files before their directory goes.
                registry = app.state.model_registry
                registry.unbind_app()
                registry.database_manager.cleanup_thread()
                registry.database_manager.dispose_all()
    # Where it is served is the deployment's, not the API's.
    document.pop("servers", None)
    return document


def render(document: Dict[str, Any]) -> str:
    """The document as deterministic JSON text."""
    return json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def export(out: Optional[str]) -> int:
    """Write the document to ``out`` (a path), or to stdout when ``out`` is
    None or ``-``."""
    text = render(openapi_document())
    if out in (None, "-"):
        sys.stdout.write(text)
    else:
        Path(str(out)).write_text(text, encoding="utf-8")
    return 0

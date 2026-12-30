# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every Python file in the extensions named here opens with the licence's
SPDX identifier (CLAUDE.md: an SPDX header on every source file). The list
is the extensions audited so far; add an extension once its files carry
the header, and the check keeps them carrying it."""

from pathlib import Path
from typing import List

import pytest

HEADER = "SPDX-License-Identifier: AGPL-3.0-or-later"
EXTENSIONS = Path(__file__).resolve().parent
CHECKED = (
    "agreements",
    "billing",
    "book",
    "cad",
    "calendar",
    "contacts",
    "ecommerce",
    "entitlements",
    "erp",
    "external_vtt",
    "fdm_sla_printing",
    "gatherings",
    "genealogy",
    "gifts",
    "health",
    "quota",
    "rooms",
    "rota",
)


def _missing(extension: str) -> List[str]:
    files = sorted((EXTENSIONS / extension).rglob("*.py"))
    assert files, f"no Python files under {extension}: is the name right?"
    return [
        str(f.relative_to(EXTENSIONS))
        for f in files
        if HEADER not in "".join(f.read_text(encoding="utf-8").splitlines(True)[:3])
    ]


@pytest.mark.parametrize("extension", CHECKED)
def test_every_file_carries_the_spdx_header(extension: str) -> None:
    assert _missing(extension) == []

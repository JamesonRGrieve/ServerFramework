# SPDX-License-Identifier: AGPL-3.0-or-later
"""Loading local_ai_torch and discovering its providers imports neither
torch nor transformers: only running a model does.

Torch.py and the three PRV_Torch_ modules imported torch (and
transformers) at module level, so every app or test that loaded the
extension paid torch's whole import even when it never ran a model. On a
contended runner that import passed the 300 s hang guard inside app boot
(SF Data's sf-data-10: 85 setup errors in sdk/SDK_routes_test).

A fresh interpreter does what boot does (import the extension, discover
its PRV_ providers, read their abilities, settings and pip requirements)
and then says which of the two are in sys.modules. Kept outside
local_ai_torch so the folder's torch probe neither skips it nor loads
torch first."""

import os
import subprocess
import sys

from zephyrex.extensions.local_ai.NativeProbe_test import (
    PROBE_TIMEOUT_SECONDS,
    REPO_ROOT,
)

DISCOVER = """
import sys
from zephyrex.extensions.local_ai_torch.EXT_Local_AI_Torch import EXT_Local_AI_Torch

providers = EXT_Local_AI_Torch.providers
for provider in providers:
    provider._abilities, provider.instance_settings, provider.dependencies
EXT_Local_AI_Torch.pip_requirements()
print("PROVIDERS:", ",".join(sorted(p.__name__ for p in providers)))
heavy = sorted(
    name for name in ("torch", "transformers") if name in sys.modules
)
print("HEAVY:", ",".join(heavy) or "nothing")
"""


def test_discovering_the_torch_providers_imports_neither_torch_nor_transformers():
    # This tree's source first, as the test run itself imports it.
    path = [str(REPO_ROOT / "src"), os.environ.get("PYTHONPATH", "")]
    done = subprocess.run(
        [sys.executable, "-c", DISCOVER],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, path))},
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert (
        "PROVIDERS: PRV_Torch_Embedding,PRV_Torch_Speech,PRV_Torch_TextGeneration"
        in done.stdout
    ), done.stdout
    assert "HEAVY: nothing" in done.stdout, done.stdout

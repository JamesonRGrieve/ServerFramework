# SPDX-License-Identifier: AGPL-3.0-or-later
"""llama.cpp's tests are left untested unless asked for (operator,
2026-12-05: "Leave GGUF untested"): without ZEPHYREX_TEST_GGUF=1 every
module here is collected as a skip, never imported, however pytest is
invoked (a path named on the command line is collected even past
--ignore). Asked for, they run only where llama.cpp's native code can:
probed in a child process first (see local_ai/NativeProbe_test), since on
a processor its wheel was not built for it dies of SIGILL and takes the
xdist worker with it."""

import os
from pathlib import Path
from typing import Any, Optional

from zephyrex.extensions.local_ai.LocalModels import models_root
from zephyrex.extensions.local_ai.NativeProbe_test import (
    gate_modules,
    native_unavailable,
    skipping_module,
)

OPT_IN = "ZEPHYREX_TEST_GGUF"
LEFT_UNTESTED = f"GGUF is left untested unless {OPT_IN}=1"

# Load the smallest cached GGUF model and evaluate a token: llama.cpp's
# compute kernels, not only its import, are what a processor may lack.
PROBE = """
import sys
import llama_cpp
llama_cpp.llama_backend_init()
if len(sys.argv) > 1:
    model = llama_cpp.Llama(model_path=sys.argv[1], n_ctx=64, verbose=False)
    model.eval(model.tokenize(b"Hi"))
"""


def smallest_cached_model() -> Optional[Path]:
    try:
        found = [p for p in models_root().glob("*/*/**/*.gguf") if p.is_file()]
    except OSError:
        return None
    return min(found, key=lambda p: p.stat().st_size) if found else None


def pytest_pycollect_makemodule(module_path: Path, parent: Any) -> Any:
    if not module_path.name.endswith("_test.py"):
        return None
    if os.environ.get(OPT_IN) != "1":
        return skipping_module(parent, module_path, LEFT_UNTESTED)
    model = smallest_cached_model()
    unavailable = native_unavailable(
        parent.config,
        "llama.cpp",
        "llama_cpp_python",
        PROBE,
        [str(model)] if model else [],
    )
    return gate_modules(module_path, parent, "llama.cpp", unavailable)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""PyTorch's tests run only where its native code can: probed in a child
process first (see local_ai/NativeProbe_test), since on a processor its
wheel was not built for it dies of SIGILL and takes the xdist worker with
it."""

from pathlib import Path
from typing import Any

from zephyrex.extensions.local_ai.NativeProbe_test import (
    gate_modules,
    native_unavailable,
)

# Import both libraries and run a matrix product and a softmax: the kernels
# the tests' models use, not only the import.
PROBE = """
import torch
import transformers
x = torch.randn(64, 64)
torch.softmax(x @ x, dim=-1).sum().item()
"""


def pytest_pycollect_makemodule(module_path: Path, parent: Any) -> Any:
    unavailable = native_unavailable(parent.config, "PyTorch", "torch", PROBE)
    return gate_modules(module_path, parent, "PyTorch", unavailable)

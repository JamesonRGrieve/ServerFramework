# SPDX-License-Identifier: AGPL-3.0-or-later
"""When a test worker runs the cyclic collector.

Garbage held in reference cycles can outlive its module, since the collector
runs by allocation counts: a worker once grew to 14 GB that way. Collecting
after every module kept it down, but each full collection walks everything
the worker holds (3.5 million objects, 3 s) whether or not the module left
anything: nearly half of shard_a's time (zxs-full-76). So it runs once the
worker's memory has grown by STEP_MB since the last one.

One module can leave as much on its own: the permission matrix boots an app
per extension, and a worker passed 7 GB inside it (zxs-full-77).
So it also runs after any test once memory has grown by TEST_STEP_MB, a step
wide enough that a module's own fixtures seldom reach it.
"""

import gc
import os
from typing import Optional

STEP_MB = 64
TEST_STEP_MB = 512

# The worker's memory after the last collection, or the least seen since.
_settled_mb: Optional[int] = None


def resident_mb() -> Optional[int]:
    """This process's resident memory; None where it can't be told (not
    Linux)."""
    try:
        with open("/proc/self/statm") as statm:
            pages = int(statm.read().split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return pages * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)


def collect_if_grown(step_mb: int = STEP_MB) -> bool:
    """Collect if this worker's memory grew by step_mb since it last did, on
    the first call, and where memory can't be told; whether it did."""
    global _settled_mb
    now = resident_mb()
    if now is not None and _settled_mb is not None and now - _settled_mb < step_mb:
        _settled_mb = min(_settled_mb, now)
        return False
    gc.collect()
    _settled_mb = resident_mb()
    return True

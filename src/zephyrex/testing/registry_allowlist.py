# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests known to leave a registry changed, each with its owner and finding.

The registry guard (``zephyrex.testing.registries``) fails a test that
removes or replaces a registry entry and does not put it back. A test listed
here is let through while its owner fixes it; once it no longer leaks, the
guard fails it until its entry is removed, so this list only shrinks.

Keys are pytest node ids; values are ``(owner, finding, what it leaves)``.
"""

from typing import Dict, Tuple

ALLOWED: Dict[str, Tuple[str, str, str]] = {}

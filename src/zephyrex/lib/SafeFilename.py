# SPDX-License-Identifier: AGPL-3.0-or-later
"""A name safe as a file name and inside a quoted ``Content-Disposition``
``filename``: what a download is saved as, built from text a user wrote (a
book's title, an app's name)."""

import re
from typing import Any, Optional

# Anything but ASCII letters, digits, ".", "_" and "-" becomes one "-": no
# path separator, quote, semicolon or line break reaches a header or a path.
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(
    text: Any, fallback: str = "file", max_length: Optional[int] = None
) -> str:
    """``text`` reduced to safe characters, each unsafe run one ``-``, with
    leading and trailing ``-`` and ``.`` trimmed (so no ``..`` or hidden
    file), cut to ``max_length``; ``fallback`` when nothing is left."""
    name = _UNSAFE.sub("-", str(text or "")).strip("-.")
    if max_length is not None:
        name = name[:max_length].rstrip("-.")
    return name or fallback

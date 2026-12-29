# SPDX-License-Identifier: AGPL-3.0-or-later
"""A small picture of an uploaded picture, for a list to show.

Made once, when the picture is uploaded, by Pillow (optional: without it no
previews are made). The upload is anyone's bytes, so only the formats an
upload may have are opened, a picture too large to hold in memory is refused
from its header, and one that can't be read simply has no preview. The
preview is a new WebP: nothing of the original's metadata (where a photo was
taken) comes along.
"""

import io
from typing import Dict, Optional

from zephyrex.lib.Logging import logger

PREVIEW_TYPE = "image/webp"
# The longest side of a preview, in pixels.
PREVIEW_SIDE = 320
# The most pixels a picture may have to get one: held in memory, at four
# bytes each, while it is made.
MAX_PIXELS = 24_000_000

_FORMATS: Dict[str, str] = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
    "image/gif": "GIF",
}


def make_preview(content_type: str, content: bytes) -> Optional[bytes]:
    """The preview of a picture, or None when it gets none. CPU work: call
    it off the event loop."""
    kind = _FORMATS.get(content_type)
    if kind is None:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(content), formats=[kind]) as picture:
            # A JPEG can be read at a fraction of its size.
            picture.draft("RGB", (PREVIEW_SIDE * 2, PREVIEW_SIDE * 2))
            if picture.width * picture.height > MAX_PIXELS:
                return None
            upright = ImageOps.exif_transpose(picture)
            see_through = "A" in upright.getbands() or "transparency" in upright.info
            small = upright.convert("RGBA" if see_through else "RGB")
            small.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
            made = io.BytesIO()
            small.save(made, "WEBP", quality=80)
            return made.getvalue()
    except Exception as error:  # noqa: BLE001 - a broken picture, not a fault
        logger.debug("No preview: %s: %s", type(error).__name__, error)
        return None

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /v1/privacy/export``: a user's data (``Export``), downloaded.

The requester's own export; ROOT and SYSTEM may name any user
(``?user_id=``), anyone else naming another user is refused.

It is a GET, so a plain link downloads it with the session cookie alone: an
attachment (``<app>-data-export-<YYYY-MM-DD>.json``), ``no-store``.

The export is built in the request, rate-limited per user: exporters return
a user's records, not files (a media exporter lists its files, it does not
inline them).
"""

from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional

from fastapi import HTTPException, Response
from pydantic import BaseModel, Field

from zephyrex.extensions.privacy.Export import ACCOUNT, export_user
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import rate_limit
from zephyrex.lib.SafeFilename import safe_filename
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin

# An export reads every extension's records about a user: a few an hour.
EXPORT_RATE_LIMIT = "5/hour"


def export_filename(moment: datetime, app_name: Optional[str] = None) -> str:
    """``<app>-data-export-<YYYY-MM-DD>.json``, the app's name (``APP_NAME``
    unless given) reduced to characters safe in a header and a file name."""
    name = env("APP_NAME") if app_name is None else app_name
    app = safe_filename(name, fallback="zephyrex")
    return f"{app}-data-export-{moment.date().isoformat()}.json"


class UserExport(BaseModel):
    user_id: str
    exported_at: datetime
    sections: Dict[str, Any] = Field(
        ...,
        description=f"Section name ({ACCOUNT!r}, then each extension's) -> its data",
    )


class PrivacyExportManager(AbstractBLLManager, RouterMixin):
    """Custom routes only: an export keeps no table."""

    prefix: ClassVar[Optional[str]] = "/v1/privacy"
    tags: ClassVar[Optional[List[str]]] = ["Privacy"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List]] = []

    @custom_route(
        method="GET",
        path="/export",
        output_model=UserExport,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        openapi_tags=("Privacy",),
        summary="Everything held about the requester (ROOT/SYSTEM: any user_id)",
    )
    @rate_limit(EXPORT_RATE_LIMIT, scope="user")
    def export_route(
        self, response: Response, user_id: Optional[str] = None
    ) -> UserExport:
        """A GET, so a plain link downloads it with the session cookie alone
        (no CSRF header): saved as a file, and never cached."""
        me = str(self.requester.id)
        target = user_id or me
        if target != me and not server_side(me):
            raise HTTPException(
                status_code=403, detail="You may export only your own data"
            )
        sections = export_user(target, self.model_registry)
        if sections is None:
            raise HTTPException(status_code=404, detail="No such account")
        now = datetime.now(timezone.utc)
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{export_filename(now)}"'
        )
        response.headers["Cache-Control"] = "no-store"
        return UserExport(user_id=target, exported_at=now, sections=sections)

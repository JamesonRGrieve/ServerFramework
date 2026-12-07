# SPDX-License-Identifier: AGPL-3.0-or-later
"""A trusted read acts as ROOT and returns only live rows, as ROOT's own
reads do; tombstones only inside ``audit_reads()``. Apps doing trusted
reads as ROOT filtered ``deleted_at IS NULL`` by hand (zephyrex-vtt: 26
sites)."""

from zephyrex.endpoints.TeamMembers_visibility_regression_test import (
    _headers,
    _team_over_rest,
)
from zephyrex.lib.Environment import env


def test_trusted_reads_leave_tombstones_out(server):
    from conftest import create_user

    from zephyrex.logic.BLL_Auth import TeamManager

    ada = create_user(server)
    live = _team_over_rest(server, ada)
    gone = _team_over_rest(server, ada)
    current = server.get(f"/v1/team/{gone}", headers=_headers(ada))
    assert current.status_code == 200, current.text
    deleted = server.delete(
        f"/v1/team/{gone}",
        headers={**_headers(ada), "If-Match": current.headers["ETag"]},
    )
    assert deleted.status_code in (200, 204), deleted.text
    registry = server.app.state.model_registry

    audit = TeamManager(model_registry=registry, requester_id=env("ROOT_ID"))
    trusted = TeamManager.trusted(registry)

    from zephyrex.database.AbstractDatabaseEntity import audit_reads

    root_ids = {
        str(t.id) for t in (audit.list(id=live) or []) + (audit.list(id=gone) or [])
    }
    with audit_reads():
        audit_ids = {
            str(t.id) for t in (audit.list(id=live) or []) + (audit.list(id=gone) or [])
        }
    trusted_ids = {
        str(t.id) for t in (trusted.list(id=live) or []) + (trusted.list(id=gone) or [])
    }

    assert root_ids == {live}  # ROOT's plain read is live
    assert gone in audit_ids  # ROOT's audit read still shows the tombstone
    assert trusted_ids == {live}


def test_read_session_ends_with_its_block(server):
    from sqlalchemy import text

    from zephyrex.logic.BLL_Auth import TeamManager

    manager = TeamManager.trusted(server.app.state.model_registry)
    with manager.read_session() as session:
        session.execute(text("select 1"))
        assert session.in_transaction()
    assert not session.in_transaction()

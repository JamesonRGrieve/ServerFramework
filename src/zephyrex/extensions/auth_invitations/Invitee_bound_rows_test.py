# SPDX-License-Identifier: AGPL-3.0-or-later
"""No client writes an invitee row bound to an account.

An address is invited once; a row naming an account (``user_id``) is that
account's own and may stand beside its address's row (1357ad64). That rule
must not let a client invite an address twice by naming an account: only
the server writes bound rows (an acceptance, a direct invitation made by
InvitationManager). No REST route and no GraphQL mutation creates or edits
an invitee row, so a ``user_id`` cannot be put on one from outside."""

from typing import Any, Set, Tuple

from fastapi.routing import iter_route_contexts

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)

_WRITES = {"POST", "PUT", "PATCH"}


def _routes(server: Any) -> Set[Tuple[str, str]]:
    found = set()
    for context in iter_route_contexts(server.app.routes):
        path = context.path or str(getattr(context.route, "path", ""))
        for method in getattr(context.route, "methods", None) or ():
            found.add((method, path))
    return found


class TestNoClientWritesABoundInvitee(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def test_the_walk_reaches_the_invitation_routes(self, server):
        routes = _routes(server)
        assert ("POST", "/v1/invitation") in routes
        # The invitees are listed under their invitation, read-only.
        assert any(m == "GET" and p.endswith("/invitee") for m, p in routes)

    def test_no_rest_route_writes_an_invitee(self, server):
        writes = {
            (method, path)
            for method, path in _routes(server)
            if method in _WRITES and "invitee" in path.lower()
        }
        assert writes == set()

    def test_no_graphql_mutation_writes_an_invitee(self, server, admin_a):
        answer = server.post(
            "/graphql",
            json={"query": "{ __schema { mutationType { fields { name } } } }"},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert not body.get("errors"), body
        fields = [
            f["name"]
            for f in (body["data"]["__schema"]["mutationType"] or {})["fields"]
        ]
        assert fields, "the walk found no mutations at all"
        assert [name for name in fields if "invitee" in name.lower()] == []

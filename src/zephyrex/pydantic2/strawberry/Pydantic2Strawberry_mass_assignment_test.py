# SPDX-License-Identifier: AGPL-3.0-or-later
"""A GraphQL create cannot set what only the server writes.

The generated input types may list more of a model than its ``Create``
schema does; whatever the client names, the record's identity and audit
fields are the server's: the field is refused by the schema, or dropped by
the manager, never stored.
"""

import uuid

import pytest

# Fixed values: a parameter drawn at import time would differ between xdist
# workers, which then disagree on the collected test ids.
FORGED_ID = "0f0f0f0f-0000-4000-8000-00000000f0f0"
FORGED_USER = "0f0f0f0f-0000-4000-8000-00000000f0f1"


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", FORGED_ID),
        ("createdByUserId", FORGED_USER),
        ("createdAt", "2001-01-01T00:00:00Z"),
        ("deletedAt", "2001-01-01T00:00:00Z"),
    ],
    ids=["id", "createdByUserId", "createdAt", "deletedAt"],
)
def test_a_create_cannot_set_server_written_fields(server, admin_a, field, value):
    name = f"MassAssign {uuid.uuid4().hex[:8]}"
    response = server.post(
        "/graphql",
        json={
            "query": "mutation ($input: TeamCreateInput!) {"
            " createTeam(input: $input) { id name createdByUserId createdAt } }",
            "variables": {"input": {"name": name, field: value}},
        },
        headers={"Authorization": f"Bearer {admin_a.jwt}"},
    )
    assert response.status_code != 500, response.text
    body = response.json()
    created = (body.get("data") or {}).get("createTeam")
    if created is None:
        # Refused outright: the input type has no such field.
        assert body.get("errors"), body
        return
    assert created["name"] == name
    assert created["id"] != FORGED_ID
    assert created["createdByUserId"] in (admin_a.id, None)
    assert not str(created.get("createdAt") or "").startswith("2001")

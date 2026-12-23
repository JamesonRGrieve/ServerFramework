# SPDX-License-Identifier: AGPL-3.0-or-later
"""Managing a record's grants takes SHARE on it, and a grant carries only
the flags its granter holds, on a real database.

The hole this closes (SF Identity's audit): ``can_manage_permissions`` let
anyone with EDIT on a record manage its grants, and nothing capped the
flags a new or changed Permission carried. So a user granted only VIEW and
EDIT could grant themselves, or anyone they could see, DELETE and SHARE,
and a SHARE holder could hand out EDIT they never had. ROOT and SYSTEM
still grant anything.
"""

import uuid
from typing import Any, Dict, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionManager
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import RotationManager
from zephyrex.testing.factories import (
    add_user_to_team,
    create_role,
    create_team,
    create_user,
)

FLAGS = ("can_view", "can_execute", "can_copy", "can_edit", "can_delete", "can_share")


def _only(*flags: str) -> Dict[str, bool]:
    return {flag: flag in flags for flag in FLAGS}


@pytest.fixture
def shared(server: Any, model_registry: Any) -> Tuple[Any, Dict[str, Any]]:
    """A rotation its owner created, and teammates the owner granted
    ``editor`` (VIEW, EDIT) and ``sharer`` (VIEW, SHARE) on it; ``other``
    holds nothing. All share a team, so every grantee is visible. The
    owner's grants are kept as ``editor_grant`` and ``sharer_grant``."""
    users = {
        name: create_user(server) for name in ("owner", "editor", "sharer", "other")
    }
    team = create_team(server, users["owner"].id, name=f"grants {uuid.uuid4().hex[:8]}")
    for name in ("editor", "sharer", "other"):
        add_user_to_team(server, users[name].id, team.id, env("USER_ROLE_ID"))
    rotation = RotationManager(
        requester_id=users["owner"].id, model_registry=model_registry
    ).create(name=f"grants {uuid.uuid4().hex}")
    owner = PermissionManager(
        requester_id=users["owner"].id, model_registry=model_registry
    )
    for name, flags in (
        ("editor", ("can_view", "can_edit")),
        ("sharer", ("can_view", "can_share")),
    ):
        users[f"{name}_grant"] = owner.create(
            resource_type="rotations",
            resource_id=rotation.id,
            user_id=users[name].id,
            **_only(*flags),
        )
    return rotation, users


def _grant(
    model_registry: Any, granter: Any, rotation: Any, grantee: Any, *flags: str
) -> Any:
    return PermissionManager(
        requester_id=granter.id, model_registry=model_registry
    ).create(
        resource_type="rotations",
        resource_id=rotation.id,
        user_id=grantee.id,
        **_only(*flags),
    )


def _refused(call: Any, *args: Any) -> None:
    with pytest.raises(HTTPException) as refused:
        call(*args)
    assert refused.value.status_code in (403, 404), refused.value.detail


def test_an_edit_holder_cannot_grant_delete(shared, model_registry):
    rotation, u = shared
    _refused(
        _grant,
        model_registry,
        u["editor"],
        rotation,
        u["other"],
        "can_view",
        "can_delete",
    )


def test_an_edit_holder_cannot_grant_itself_share(shared, model_registry):
    rotation, u = shared
    _refused(
        _grant,
        model_registry,
        u["editor"],
        rotation,
        u["editor"],
        "can_view",
        "can_share",
    )


def test_an_edit_holder_cannot_manage_grants_at_all(shared, model_registry):
    rotation, u = shared
    _refused(_grant, model_registry, u["editor"], rotation, u["other"], "can_view")


def test_a_share_holder_grants_what_it_holds(shared, model_registry):
    rotation, u = shared
    grant = _grant(
        model_registry, u["sharer"], rotation, u["other"], "can_view", "can_share"
    )
    assert grant.can_share and grant.can_view


def test_a_share_holder_cannot_grant_what_it_lacks(shared, model_registry):
    rotation, u = shared
    for flag in ("can_edit", "can_delete", "can_execute", "can_copy"):
        _refused(
            _grant, model_registry, u["sharer"], rotation, u["other"], "can_view", flag
        )


def test_a_share_holder_cannot_raise_its_own_grant(shared, model_registry):
    """Updating a grant is managing it: the new flags are capped the same."""
    rotation, u = shared
    grant = _grant(model_registry, u["sharer"], rotation, u["other"], "can_view")
    manager = PermissionManager(
        requester_id=u["sharer"].id, model_registry=model_registry
    )
    with pytest.raises(HTTPException) as refused:
        manager.update(grant.id, can_edit=True)
    assert refused.value.status_code in (403, 404), refused.value.detail


def test_the_owner_grants_every_flag(shared, model_registry):
    rotation, u = shared
    grant = _grant(model_registry, u["owner"], rotation, u["other"], *FLAGS)
    assert all(getattr(grant, flag) for flag in FLAGS)


@pytest.mark.parametrize("granter", ["ROOT_ID", "SYSTEM_ID"])
def test_root_and_system_grant_every_flag(shared, model_registry, granter):
    rotation, u = shared
    grant = PermissionManager(
        requester_id=env(granter), model_registry=model_registry
    ).create(
        resource_type="rotations",
        resource_id=rotation.id,
        user_id=u["other"].id,
        **_only(*FLAGS),
    )
    assert all(getattr(grant, flag) for flag in FLAGS)


@pytest.mark.parametrize("field", ["role_id", "resource_id"])
def test_a_grant_cannot_be_moved(shared, model_registry, server, field):
    """Moving a grant to another record or role would skip the checks a new
    grant there gets: revoke it and grant anew."""
    rotation, u = shared
    grant = _grant(model_registry, u["sharer"], rotation, u["other"], "can_view")
    if field == "role_id":
        team = create_team(server, u["sharer"].id, name=f"move {uuid.uuid4().hex[:8]}")
        target = create_role(
            server, u["sharer"].id, team.id, name=f"mv_{uuid.uuid4().hex[:8]}"
        ).id
    else:
        target = (
            RotationManager(requester_id=u["sharer"].id, model_registry=model_registry)
            .create(name=f"move {uuid.uuid4().hex}")
            .id
        )
    manager = PermissionManager(
        requester_id=u["sharer"].id, model_registry=model_registry
    )
    with pytest.raises(HTTPException) as refused:
        manager.update(grant.id, **{field: target})
    assert refused.value.status_code in (403, 404, 422), refused.value.detail


def test_the_permission_check_recognises_the_permission_class(model_registry):
    """The check once keyed on the class's name; it keys on the class now,
    and must match the real Permission table and nothing else."""
    from zephyrex.database.StaticPermissions import _is_permission_class
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel
    from zephyrex.logic.BLL_Providers import RotationModel

    base = model_registry.DB.manager.Base
    assert _is_permission_class(PermissionModel.DB(base))
    assert not _is_permission_class(RotationModel.DB(base))
    assert not _is_permission_class(PermissionModel)


def test_a_creator_without_share_cannot_revoke(shared, model_registry):
    """The sharer grants ``other``, then loses SHARE: its grant stays."""
    rotation, u = shared
    grant = _grant(model_registry, u["sharer"], rotation, u["other"], "can_view")
    PermissionManager(requester_id=u["owner"].id, model_registry=model_registry).update(
        u["sharer_grant"].id, can_share=False
    )
    sharer = PermissionManager(
        requester_id=u["sharer"].id, model_registry=model_registry
    )
    with pytest.raises(HTTPException) as refused:
        sharer.delete(id=grant.id)
    assert refused.value.status_code in (403, 404), refused.value.detail
    other = RotationManager(requester_id=u["other"].id, model_registry=model_registry)
    assert other.get(id=rotation.id).id == rotation.id


def test_an_edit_holder_cannot_revoke_anothers_grant(shared, model_registry):
    rotation, u = shared
    editor = PermissionManager(
        requester_id=u["editor"].id, model_registry=model_registry
    )
    with pytest.raises(HTTPException) as refused:
        editor.delete(id=u["sharer_grant"].id)
    assert refused.value.status_code in (403, 404), refused.value.detail


def test_a_grantee_can_give_up_its_own_access(shared, model_registry):
    rotation, u = shared
    PermissionManager(
        requester_id=u["editor"].id, model_registry=model_registry
    ).delete(id=u["editor_grant"].id)
    editor = RotationManager(requester_id=u["editor"].id, model_registry=model_registry)
    with pytest.raises(HTTPException):
        editor.get(id=rotation.id)
    assert _deleted_by(model_registry, u["editor_grant"].id) == u["editor"].id


def test_a_share_holder_revokes_a_grant_it_did_not_make(shared, model_registry):
    """SHARE is what revocation takes, whoever made the grant."""
    rotation, u = shared
    PermissionManager(
        requester_id=u["sharer"].id, model_registry=model_registry
    ).delete(id=u["editor_grant"].id)
    editor = RotationManager(requester_id=u["editor"].id, model_registry=model_registry)
    with pytest.raises(HTTPException):
        editor.get(id=rotation.id)
    assert _deleted_by(model_registry, u["editor_grant"].id) == u["sharer"].id


def test_a_delete_holder_revokes_a_grant_it_did_not_make(shared, model_registry):
    """Whoever may delete the record may remove it with every grant on it, so
    DELETE without SHARE revokes too (finding 17: a team admin could delete a
    team record but not revoke a grant on it)."""
    rotation, u = shared
    _grant(model_registry, u["owner"], rotation, u["other"], "can_view", "can_delete")
    PermissionManager(
        requester_id=u["other"].id, model_registry=model_registry
    ).delete(id=u["editor_grant"].id)
    editor = RotationManager(requester_id=u["editor"].id, model_registry=model_registry)
    with pytest.raises(HTTPException):
        editor.get(id=rotation.id)
    assert _deleted_by(model_registry, u["editor_grant"].id) == u["other"].id


def test_only_root_and_system_deletes_take_an_on_behalf_stamp(shared, model_registry):
    """A user's own delete is stamped with that user, inside the block too:
    the block cannot misattribute what a user does."""
    from zephyrex.database.AbstractDatabaseEntity import (
        audit_reads,
        deleted_on_behalf_of,
    )
    from zephyrex.logic.BLL_Providers import RotationModel

    _, u = shared
    owned = RotationManager(requester_id=u["owner"].id, model_registry=model_registry)
    rotation = owned.create(name=f"stamp {uuid.uuid4().hex}")
    with deleted_on_behalf_of(u["other"].id):
        owned.delete(id=rotation.id)
    with audit_reads():
        row = RotationModel.DB(model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=rotation.id,
            return_type="db",
        )
    assert row.deleted_by_user_id == u["owner"].id


def _deleted_by(model_registry: Any, grant_id: str) -> Any:
    from zephyrex.database.AbstractDatabaseEntity import audit_reads
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel

    with audit_reads():
        row = PermissionModel.DB(model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=grant_id,
            return_type="db",
        )
    assert row.deleted_at is not None
    return row.deleted_by_user_id


def test_a_user_with_nothing_on_a_record_cannot_grant_on_it(shared, model_registry):
    """The management check never ran before this fix (it keyed on a class
    name the generated class does not have, and its resource lookup found no
    table), so anyone could grant on any record."""
    rotation, u = shared
    _refused(_grant, model_registry, u["other"], rotation, u["other"], *FLAGS)


def test_the_resource_lookup_finds_a_real_table(model_registry):
    from zephyrex.database.StaticPermissions import _mapped_class_for_table
    from zephyrex.logic.BLL_Providers import RotationModel

    base = model_registry.DB.manager.Base
    assert _mapped_class_for_table(base, "rotations") is RotationModel.DB(base)
    assert _mapped_class_for_table(base, "no_such_table") is None


def test_the_gate_matches_whatever_class_maps_the_permissions_table(model_registry):
    """Guard against the bug class itself. The management check is gated on
    recognising the Permission class, and twice that recognition keyed on a
    name the generated class did not have, so the check silently never ran.
    Here the class is found from the table, not named: whatever the registry
    maps to ``permissions`` must pass the gate, and no other mapped class
    may."""
    from zephyrex.database.StaticPermissions import (
        _is_permission_class,
        _mapped_class_for_table,
    )

    base = model_registry.DB.manager.Base
    permission_cls = _mapped_class_for_table(base, "permissions")
    assert permission_cls is not None, "no class maps the permissions table"
    assert _is_permission_class(permission_cls)
    others = [
        mapper.class_
        for mapper in base.registry.mappers
        if getattr(mapper.class_, "__tablename__", None) != "permissions"
    ]
    assert others, "the registry maps nothing else to compare against"
    assert not any(_is_permission_class(cls) for cls in others)

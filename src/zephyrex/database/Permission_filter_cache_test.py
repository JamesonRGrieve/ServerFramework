# SPDX-License-Identifier: AGPL-3.0-or-later
"""A built permission filter is reused for the same requester, table and
level, and never for anyone or anything else.

Building one was about 40% of a list call's CPU (sf-data-01). It reads no
row, so reusing it cannot carry one requester's access over to another
read: grants, memberships and expiry are evaluated by the database each time
the statement runs (Permission_revocation_test.py holds that end to end)."""

import uuid
from typing import Any, Iterator, cast

import pytest

from zephyrex.database import StaticPermissions
from zephyrex.database.StaticPermissions import (
    PermissionType,
    clear_permission_filter_cache,
    generate_permission_filter,
    permission_filter_cache_status,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.Metrics import (
    InMemoryMetricsBackend,
    get_metrics_backend,
    set_metrics_backend,
)
from zephyrex.logic.BLL_Auth import TeamManager, TeamModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@pytest.fixture
def base(model_registry: Any) -> Iterator[Any]:
    base = model_registry.DB.manager.Base
    clear_permission_filter_cache(base)
    yield base
    clear_permission_filter_cache(base)


def _filter(
    user_id: str, base: Any, level: PermissionType = PermissionType.VIEW, **kwargs: Any
) -> Any:
    return generate_permission_filter(
        user_id, TeamModel.DB(base), cast(Any, None), base, level, **kwargs
    )


def _kept(base: Any) -> Any:
    """The filters ``base``'s cache holds."""
    return getattr(base, StaticPermissions._PERMISSION_FILTERS_ATTR).filters


def test_the_same_read_reuses_the_filter(base: Any) -> None:
    user = str(uuid.uuid4())
    assert _filter(user, base) is _filter(user, base)


def test_the_status_counts_hits_misses_and_evictions(
    base: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(StaticPermissions, "_PERMISSION_FILTER_CACHE_SIZE", 1)
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    before = permission_filter_cache_status(base)
    _filter(first, base)
    _filter(first, base)
    _filter(second, base)
    after = permission_filter_cache_status(base)
    assert (after["entries"], after["capacity"]) == (1, 1)
    assert after["hits"] - before["hits"] == 1
    assert after["misses"] - before["misses"] == 2
    assert after["evictions"] - before["evictions"] == 1


def test_a_refresh_reports_the_cache(model_registry: Any, base: Any) -> None:
    metrics, installed = InMemoryMetricsBackend(), get_metrics_backend()
    _filter(str(uuid.uuid4()), base)
    set_metrics_backend(metrics)
    try:
        model_registry.DB.manager.pool_monitor.refresh()
    finally:
        set_metrics_backend(installed)
    none: frozenset = frozenset()
    assert metrics.gauges[("permission_filter_cache_entries", none)] >= 1
    assert metrics.gauges[("permission_filter_cache_misses", none)] >= 1


def test_each_requester_level_and_flag_has_its_own(base: Any) -> None:
    user, other = str(uuid.uuid4()), str(uuid.uuid4())
    view = _filter(user, base)
    assert _filter(other, base) is not view
    assert _filter(user, base, PermissionType.EDIT) is not view
    assert _filter(user, base, include_deleted=True) is not view
    assert _filter(user, base, minimum_role="admin") is not view


def test_a_changed_hook_builds_afresh(
    base: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = str(uuid.uuid4())
    before = _filter(user, base)
    monkeypatch.setitem(StaticPermissions._acl_hooks, "permission_db_class", None)
    without_acl = _filter(user, base)
    assert without_acl is not before
    monkeypatch.undo()
    assert _filter(user, base) is before


def test_the_cache_is_bounded(base: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(StaticPermissions, "_PERMISSION_FILTER_CACHE_SIZE", 3)
    first = _filter(str(uuid.uuid4()), base)
    for _ in range(3):
        _filter(str(uuid.uuid4()), base)
    assert len(_kept(base)) == 3
    assert all(kept is not first for kept in _kept(base).values())


def test_a_reused_filter_follows_membership_changes(
    server: Any, model_registry: Any, base: Any
) -> None:
    """The filter reused across reads still answers to the rows: a member
    added after the first read sees the team on the next."""
    owner, joiner = create_user(server), create_user(server)
    team = create_team(server, owner.id, name=f"cache {uuid.uuid4().hex[:8]}")
    teams = TeamManager(requester_id=joiner.id, model_registry=model_registry)
    assert team.id not in {listed.id for listed in teams.list()}
    add_user_to_team(server, joiner.id, team.id, env("USER_ROLE_ID"))
    assert team.id in {listed.id for listed in teams.list()}


def test_concurrent_reads_share_one_filter_per_key(base: Any) -> None:
    """CRUD runs on threadpool workers: many threads asking at once get one
    filter per requester, and the cache stays within its bound."""
    from concurrent.futures import ThreadPoolExecutor

    users = [str(uuid.uuid4()) for _ in range(8)]
    asks = [users[index % len(users)] for index in range(400)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        got = list(pool.map(lambda user: (user, _filter(user, base)), asks))
    by_user: dict = {}
    for user, built in got:
        by_user.setdefault(user, set()).add(id(built))
    assert all(len(built) == 1 for built in by_user.values())
    for user in users:
        assert by_user[user] == {id(_filter(user, base))}
    assert len(_kept(base)) <= (StaticPermissions._PERMISSION_FILTER_CACHE_SIZE)


def test_a_dropped_base_takes_its_filters_with_it() -> None:
    """Each base keeps its own filters, and nothing else refers to a base:
    an app that is dropped (a test's, a rebuilt one) is collected with them,
    and a filter built on one base is never offered to another."""
    import gc
    import weakref

    from sqlalchemy import Column, String
    from sqlalchemy.orm import declarative_base

    def build() -> Any:
        dropped = declarative_base()

        class Note(dropped):  # type: ignore[valid-type, misc]
            __tablename__ = "permission_filter_cache_notes"
            id = Column(String, primary_key=True)
            user_id = Column(String)

        # As ROOT, so only this cache (not the auth models a member's
        # filter maps on the base) is under test; its key holds Note.
        built = generate_permission_filter(
            env("ROOT_ID"), Note, cast(Any, None), dropped, PermissionType.VIEW
        )
        assert len(_kept(dropped)) == 1
        other = declarative_base()
        assert not hasattr(other, StaticPermissions._PERMISSION_FILTERS_ATTR)
        del built
        return weakref.ref(dropped)

    gone = build()
    gc.collect()
    assert gone() is None, [type(r) for r in gc.get_referrers(gone())]

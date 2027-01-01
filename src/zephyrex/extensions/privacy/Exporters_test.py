# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every extension that erases a user's data exports it too, so the two
cannot drift; in an app with them all, each exporter runs and returns the
user's own live rows: not another user's, not a deleted one, no secret. What
an export reads doesn't grow with what other users have."""

import importlib
import os
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, update

from zephyrex.extensions.privacy import Erasure, Export
from zephyrex.logic.RootAccess import db_for
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

EXTENSIONS = Path(__file__).resolve().parent.parent
_ERASER = re.compile(r"""^register_eraser\(\s*["']([a-z_]+)["']""", re.M)


def _erasing_modules() -> Dict[str, str]:
    """Eraser name -> the module registering it, from the source: every
    in-framework extension, loaded here or not."""
    found: Dict[str, str] = {}
    for path in sorted(EXTENSIONS.glob("*/*.py")):
        if path.name.endswith("_test.py"):
            continue
        for name in _ERASER.findall(path.read_text(encoding="utf-8")):
            relative = path.relative_to(EXTENSIONS.parent).with_suffix("")
            found[name] = "zephyrex." + ".".join(relative.parts)
    return found


ERASING = _erasing_modules()


def test_the_source_has_erasers_to_check() -> None:
    assert {"genealogy", "health", "auth_session", "payment"} <= set(ERASING)


def test_every_eraser_has_an_exporter() -> None:
    for module in ERASING.values():
        importlib.import_module(module)
    assert set(ERASING) <= set(Erasure.registered_erasers())
    assert Export.missing_exporters(ERASING) == frozenset()


def test_a_missing_exporter_is_named() -> None:
    assert Export.missing_exporters(["no_such_extension"]) == frozenset(
        {"no_such_extension"}
    )


def test_the_boot_warns_of_a_missing_exporter() -> None:
    from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
    from zephyrex.lib.Logging import logger

    lines: List[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    Erasure.register_eraser("exporterless_test", lambda user_id, registry: None)
    try:
        EXT_Privacy.on_initialize()
    finally:
        Erasure._ERASERS.pop("exporterless_test", None)
        logger.remove(sink)
    assert any("exporterless_test" in line for line in lines)


# -- In an app with every erasing extension ------------------------------------


@pytest.fixture(scope="module")
def server(request: pytest.FixtureRequest) -> Any:
    from conftest import CORE_COMPANION_EXTENSIONS

    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    prepare_test_registry()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    names = [
        "privacy",
        *sorted(set(ERASING) - {"privacy"}),
        "conversations",  # exports, and has no eraser
        *CORE_COMPANION_EXTENSIONS,
    ]
    app = build_for(
        request,
        db_prefix=f"test.privacy_exporters.{worker}",
        extensions=",".join(dict.fromkeys(names)),
    )
    yield TestClient(app)


def _registry(server: Any) -> Any:
    return server.app.state.model_registry


def _create(server: Any, user: Any, model: Any, **fields: Any) -> Any:
    registry = _registry(server)
    return db_for(model, registry).create(
        requester_id=user.id,
        model_registry=registry,
        return_type="dto",
        override_dto=model,
        **fields,
    )


def _delete(server: Any, user: Any, model: Any, row_id: str) -> None:
    registry = _registry(server)
    db = db_for(model, registry)
    db.delete(requester_id=user.id, model_registry=registry, filters=[db.id == row_id])


def _export(server: Any, user: Any) -> Dict[str, Any]:
    response = server.get(
        "/v1/privacy/export", headers={"Authorization": f"Bearer {user.jwt}"}
    )
    assert response.status_code == 200, response.text
    sections: Dict[str, Any] = response.json()["sections"]
    return sections


def _ids(rows: List[Dict[str, Any]]) -> FrozenSet[str]:
    return frozenset(row["id"] for row in rows)


def test_every_section_exports_for_a_new_user(server: Any) -> None:
    sections = _export(server, create_user(server))
    assert set(ERASING) <= set(sections)
    failed = {name for name, section in sections.items() if "_error" in section}
    assert failed == set()


def test_a_user_gets_their_own_live_rows(server: Any) -> None:
    from zephyrex.extensions.genealogy.BLL_Genealogy import PersonModel
    from zephyrex.extensions.gifts.BLL_Gifts import GiftModel
    from zephyrex.extensions.health.BLL_Health import HealthWeightModel

    user, other = create_user(server), create_user(server)
    now = datetime.now(timezone.utc)
    kept = _create(server, user, GiftModel, for_name="Sam", title="A kite")
    gone = _create(server, user, GiftModel, for_name="Sam", title="A ball")
    _delete(server, user, GiftModel, gone.id)
    theirs = _create(server, other, GiftModel, for_name="Kim", title="A book")
    weight = _create(server, user, HealthWeightModel, measured_at=now, weight_kg=70.5)
    _create(server, other, HealthWeightModel, measured_at=now, weight_kg=80.0)
    person = _create(server, user, PersonModel, name="Gran", birth_date="--07-12")
    _create(server, other, PersonModel, name="Not yours")

    sections = _export(server, user)
    assert _ids(sections["gifts"]["gifts"]) == {kept.id}
    assert gone.id not in str(sections) and theirs.id not in str(sections)
    assert _ids(sections["health"]["weights"]) == {weight.id}
    assert sections["health"]["weights"][0]["weight_kg"] == 70.5
    persons = sections["genealogy"]["persons"]
    assert _ids(persons) == {person.id}
    assert persons[0]["birth_date"] == "--07-12"
    assert "Not yours" not in str(sections)


def test_sessions_export_without_their_secrets(server: Any) -> None:
    from zephyrex.extensions.auth_session.BLL_Session import SessionModel

    user = create_user(server)
    secret = [
        name for name, info in SessionModel.model_fields.items() if info.exclude is True
    ]
    assert secret  # a session has write-only fields to keep out
    sessions = _export(server, user)["auth_session"]["sessions"]
    for row in sessions:
        assert not set(secret) & set(row)


# -- What an export reads ------------------------------------------------------


def _filled(
    conn: Any, column: Any, required: bool, user_id: str, made: Dict[str, str]
) -> Any:
    """A value for ``column`` in a row that is ``user_id``'s."""
    if column.name.endswith("user_id") and not column.name.startswith("deleted_by"):
        return user_id
    if not required:
        return None
    for key in column.foreign_keys:
        target = key.column.table
        return made.get(target.name) or conn.execute(select(key.column)).scalar()
    kind = column.type.python_type
    if kind is str:
        return str(uuid.uuid4())[: getattr(column.type, "length", None)]
    now = datetime.now(timezone.utc)
    return {datetime: now, date: now.date()}.get(kind) or kind()


def _fill(engine: Any, tables: List[Any], user_id: str) -> None:
    """A row of ``user_id``'s in each of ``tables``, in dependency order. The
    database says what a row needs: it can ask for more than the model does."""
    made: Dict[str, str] = {}
    database = inspect(engine)
    needed = {
        (table.name, column["name"])
        for table in tables
        for column in database.get_columns(table.name)
        if not column["nullable"]
    }
    with engine.begin() as conn:
        for table in tables:
            row = {
                c.name: _filled(conn, c, (table.name, c.name) in needed, user_id, made)
                for c in table.columns
            }
            conn.execute(insert(table), [row])
            made[table.name] = row["id"]


def _probe_export(context: ProbeContext) -> Any:
    return context.server.get("/v1/privacy/export", headers=context.headers)


QUERY_PROBES = {"PrivacyExportManager.export_route": _probe_export}


def test_query_probes_flat_with_unrelated_data(server: Any) -> None:
    """An export reads the user's own rows in every section, however many
    everyone else has: another user has one in every table of every
    extension that exports."""
    prober, other = create_user(server), create_user(server)
    sections = set(_export(server, create_user(server))) - {Export.ACCOUNT}
    assert {"conversations", *ERASING} <= sections
    database = _registry(server).database_manager
    metadata = database.Base.metadata
    exporting = {t.name for name in sections for t in extension_tables(metadata, name)}
    tables = [table for table in metadata.sorted_tables if table.name in exporting]
    assert {"messages", "payments", "gifts"} <= exporting
    _fill(database.engine, tables, other.id)
    # A copied row keeps its user, so copies of the prober's own session would
    # be theirs to export. Sign-in finds the session by its key, not its user.
    sessions = metadata.tables["sessions"]
    with database.engine.begin() as conn:
        conn.execute(
            update(sessions)
            .where(sessions.c.user_id == prober.id)
            .values(user_id=other.id)
        )
    routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
    assert {route.key for route in routes} == set(QUERY_PROBES)
    assert_probes_flat(
        routes,
        QUERY_PROBES,
        ProbeContext(
            server=server,
            user=prober,
            team=None,
            entity=None,
            headers={"Authorization": f"Bearer {prober.jwt}"},
        ),
        database.engine,
        tables,
    )

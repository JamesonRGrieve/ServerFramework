# SPDX-License-Identifier: AGPL-3.0-or-later
"""The created_at list indexes: each extension's migration builds exactly
what its model declares (columns AND partial predicate, which alembic's
comparison does not check), and its downgrade and upgrade round-trip.

Runs on SQLite, and on PostgreSQL under the PostgresTestDatabases plugin,
where the migrations build CONCURRENTLY.
"""

import importlib.util
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional, Tuple

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from zephyrex.testing import fixtures
from zephyrex.testing.apps import boot

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"
LIVE = "deleted_at IS NULL"

# extension -> (migration file, [(index, table, columns, predicate)])
# The predicates are written out here on purpose: a model or migration
# that changes one (an enum value's casing) fails this test loudly.
CASES: Dict[str, Tuple[str, List[Tuple[str, str, Tuple[str, ...], Optional[str]]]]] = {
    "conversations": (
        "002_list_order_index.py",
        [
            (
                "ix_messages_conversation_created_live",
                "messages",
                ("conversation_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "ai_agents": (
        "004_list_order_index.py",
        [
            (
                "ix_activities_invocation_created_live",
                "activities",
                ("invocation_instance_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "ai_chains": (
        "002_list_order_index.py",
        [
            (
                "ix_chain_runs_chain_created_live",
                "chain_runs",
                ("chain_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "auth_notifications": (
        "003_list_order_index.py",
        [
            (
                "ix_user_notifications_user_created_live",
                "user_notifications",
                ("user_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "auth_session": (
        "002_list_order_index.py",
        [
            (
                "ix_sessions_user_created_live",
                "sessions",
                ("user_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "scim_consumer": (
        "002_list_order_index.py",
        [
            (
                "ix_scim_provisioning_logs_connection_created_live",
                "scim_provisioning_logs",
                ("scim_connection_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "scim_provider": (
        "002_list_order_index.py",
        [
            (
                "ix_scim_sync_logs_instance_created_live",
                "scim_sync_logs",
                ("provider_instance_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "meta_logging": (
        "003_list_order_index.py",
        [
            ("ix_audit_logs_created_live", "audit_logs", ("created_at", "id"), LIVE),
            ("ix_system_logs_created_live", "system_logs", ("created_at", "id"), LIVE),
        ],
    ),
    "health": (
        "003_list_order_index.py",
        [
            (
                "ix_health_activities_user_created_live",
                "health_activities",
                ("user_id", "created_at", "id"),
                LIVE,
            )
        ],
    ),
    "webhooks": (
        "002_list_order_and_due_index.py",
        [
            (
                "ix_webhook_deliveries_subscription_created_live",
                "webhook_deliveries",
                ("webhook_subscription_id", "created_at", "id"),
                LIVE,
            ),
            (
                "ix_webhook_deliveries_pending_due",
                "webhook_deliveries",
                ("next_attempt_at",),
                "status = 'pending' AND deleted_at IS NULL",
            ),
        ],
    ),
    "attachments": (
        "002_assets_uploader_index.py",
        [
            (
                "ix_assets_created_by_live",
                "assets",
                ("created_by_user_id",),
                LIVE,
            )
        ],
    ),
    # Declared only: auth_lockout 001 already builds it (not partial).
    "auth_lockout": (
        "",
        [
            (
                "ix_failed_login_attempts_user_created",
                "failed_login_attempts",
                ("user_id", "created_at"),
                None,
            )
        ],
    ),
}


def _normal(predicate: Optional[str]) -> str:
    """A predicate as PostgreSQL and SQLite both store it, compared loosely:
    casts, parentheses, quoting and case dropped; the literal kept."""
    if predicate is None:
        return ""
    text = re.sub(r"::[a-z ]+", "", predicate.lower())
    text = text.replace("(", "").replace(")", "").replace('"', "")
    # PostgreSQL renders "(status)::text = 'pending'": once the cast and
    # brackets are gone, space every comparison the same way.
    text = re.sub(r"\s*(<>|!=|<=|>=|=|<|>)\s*", r" \1 ", text)
    return re.sub(r"\s+", " ", text).strip()


def _reflected(connection: Any, table: str) -> Dict[str, Tuple[Tuple[str, ...], str]]:
    """The table's indexes as the database has them: columns and predicate."""
    found: Dict[str, Tuple[Tuple[str, ...], str]] = {}
    dialect = connection.dialect.name
    for index in sa.inspect(connection).get_indexes(table):
        predicate = ""
        if dialect == "postgresql":
            row = connection.execute(
                sa.text(
                    "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n"
                ),
                {"n": index["name"]},
            ).scalar()
            predicate = row or ""
        elif dialect == "sqlite":
            sql = connection.execute(
                sa.text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:n"),
                {"n": index["name"]},
            ).scalar()
            match = re.search(r"\bWHERE\b(.*)$", sql or "", re.IGNORECASE | re.S)
            predicate = match.group(1) if match else ""
        found[index["name"]] = (tuple(index["column_names"]), _normal(predicate))
    return found


def _migration(extension: str, filename: str) -> ModuleType:
    path = EXTENSIONS / extension / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(f"ix_{extension}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _declared(app: Any, table: str) -> Dict[str, Tuple[Tuple[str, ...], str]]:
    """What the extension's model declares for ``table`` (its TableIndexes)."""
    metadata = app.state.model_registry.DB.manager.Base.metadata
    declared = {}
    for index in metadata.tables[table].indexes:
        where = index.dialect_options["postgresql"].get("where")
        declared[index.name] = (
            tuple(c.name for c in index.columns),
            _normal(str(where) if where is not None else None),
        )
    return declared


@pytest.mark.parametrize("extension", sorted(CASES))
def test_the_migration_builds_what_the_model_declares_and_round_trips(
    extension: str, tmp_path: Path
) -> None:
    filename, indexes = CASES[extension]
    app = boot(extension, tmp_path, "listorder", migrated_only=True)
    try:
        engine = app.state.model_registry.DB.manager.engine
        tables = {table for _, table, _, _ in indexes}

        def check(present: bool) -> None:
            with engine.connect() as connection:
                for table in tables:
                    reflected = _reflected(connection, table)
                    declared = _declared(app, table)
                    for name, t, columns, predicate in indexes:
                        if t != table:
                            continue
                        expected = (columns, _normal(predicate))
                        if present:
                            assert reflected.get(name) == expected, (name, reflected)
                            assert declared.get(name) == expected, (name, declared)
                        else:
                            assert name not in reflected, name

        check(present=True)
        if not filename:
            return
        module = _migration(extension, filename)
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context), context.begin_transaction():
                module.downgrade()
            connection.commit()
        check(present=False)
        if extension == "webhooks":
            with engine.connect() as connection:
                old = _reflected(connection, "webhook_deliveries")
            assert old.get("ix_webhook_deliveries_due") == (
                ("status", "next_attempt_at"),
                "",
            )
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context), context.begin_transaction():
                module.upgrade()
            connection.commit()
        check(present=True)
        if extension == "webhooks":
            with engine.connect() as connection:
                assert "ix_webhook_deliveries_due" not in _reflected(
                    connection, "webhook_deliveries"
                )
    finally:
        fixtures.dispose_test_app(app)


def test_the_lockout_count_plan_on_postgresql(tmp_path: Path) -> None:
    """EXPLAIN of the login threshold's count, as the manager issues it,
    over enough rows for the planner to choose (Zephyrex Server's #6): does
    ix_failed_login_attempts_user_created serve it, or does the permission
    filter stop it? Recorded for the report; asserts only that it ran."""
    if os.environ.get("DATABASE_TYPE") != "postgresql":
        pytest.skip("the plan question is PostgreSQL's")
    from zephyrex.extensions.auth_lockout.BLL_Lockout import (
        FailedLoginAttemptManager,
    )

    app = boot("auth_lockout", tmp_path, "lockoutplan", migrated_only=True)
    try:
        registry = app.state.model_registry
        engine = registry.DB.manager.engine
        users = [str(uuid.uuid4()) for _ in range(500)]
        now = datetime.now(timezone.utc)
        rows = [
            {
                "id": str(uuid.uuid4()),
                "user_id": users[i % len(users)],
                "ip_address": "203.0.113.1",
                "created_at": now - timedelta(minutes=i % 600),
                "created_by_user_id": users[i % len(users)],
            }
            for i in range(50000)
        ]
        table = sa.Table("failed_login_attempts", sa.MetaData(), autoload_with=engine)
        with engine.begin() as connection:
            connection.execute(sa.insert(table), rows)
            connection.execute(sa.text("ANALYZE failed_login_attempts"))

        seen: List[Tuple[str, Any]] = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if "failed_login_attempts" in statement and "count" in statement.lower():
                seen.append((statement, parameters))

        sa.event.listen(engine, "before_cursor_execute", capture)
        try:
            # As the login threshold reads it: as the server.
            FailedLoginAttemptManager.as_root(registry).count_recent(users[0])
        finally:
            sa.event.remove(engine, "before_cursor_execute", capture)
        assert seen, "the count issued no statement on failed_login_attempts"
        statement, parameters = seen[-1]
        with engine.connect() as connection:
            plan = [
                r[0]
                for r in connection.exec_driver_sql(
                    "EXPLAIN " + statement, parameters
                ).fetchall()
            ]
        # The plan is kept only for a trace run (SQLTRACE_DIR); otherwise it
        # would land in the working tree of whoever ran the suite.
        out = os.environ.get("SQLTRACE_DIR")
        if out:
            with open(os.path.join(out, "lockout_plan.jsonl"), "a") as handle:
                handle.write(
                    json.dumps({"statement": statement, "plan": plan}, default=str)
                    + "\n"
                )
    finally:
        fixtures.dispose_test_app(app)

# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, List
from unittest.mock import patch

import pytest
from sqlalchemy import Column, Integer, String, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from zephyrex.database.DatabaseManager import (
    DatabaseManager,
    Operation,
    db_name_to_path,
    get_database_info,
    setup_sqlite_for_regex,
)
from zephyrex.lib.Logging import logger


@pytest.fixture(autouse=True)
def _managers_disposed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Dispose every DatabaseManager a test builds. The tests make them
    directly and let them go, so their SQLite pools held 11 descriptors on
    test.static.test_db.db past the module's end, and the harness's leak
    check failed the module's last test (test_close_worker) for all of
    them."""
    made: List[DatabaseManager] = []
    init = DatabaseManager.__init__

    def recording(self: DatabaseManager, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        made.append(self)  # built: one that raised has nothing to dispose

    monkeypatch.setattr(DatabaseManager, "__init__", recording)
    yield
    for manager in made:
        manager.dispose_all()


# Database name constants for testing
TEST_STATIC_DB_NAME = "test.static.db"
TEST_STATIC_DB_BASE_NAME = "test.static.db.base"
TEST_DB_NAME = "test_db"
CRUD_TEST_DB_NAME = "crud_test"
REGEX_TEST_DB_NAME = "regex_test"
FILE_TEST_DB_NAME = "file_test"
DIR_TEST_DB_NAME = "dir_test"
ASYNC_TEST_DB_NAME = "async_test"
ASYNC_TRANS_TEST_DB_NAME = "async_trans_test"

# Database isolation prefix constants
TEST_STATIC_PREFIX = "test.static"
TEST_STATIC_PREFIX_1 = "test.static.1"
TEST_STATIC_PREFIX_2 = "test.static.2"


def cleanup_test_database_files(db_name: str, search_directories: list | None = None):
    """Clean up test database files from common locations.

    Args:
        db_name: Database name to clean up (e.g., "test.migration.meta")
        search_directories: List of directories to search for database files.
                          If None, searches common test locations.
    """
    if search_directories is None:
        # Default search locations relative to current file
        current_dir = Path(__file__).parent
        search_directories = [
            current_dir.parent,  # Parent of database dir
            current_dir,  # Database dir itself
            Path("."),  # Current working directory
            current_dir.parent.parent,  # src directory
        ]

    # Convert to Path objects if they aren't already
    search_directories = [Path(d) for d in search_directories]

    # Generate database file paths to check
    test_db_patterns = []
    for directory in search_directories:
        try:
            db_path = db_name_to_path(db_name, str(directory))
            test_db_patterns.append(Path(db_path))
        except Exception as e:
            logger.debug(f"Could not generate path for {db_name} in {directory}: {e}")

    # Add legacy patterns
    test_db_patterns.extend(
        [
            Path("zephyrex.database.test.db"),  # Legacy pattern
            Path(f"{db_name}.db"),  # Simple filename in current dir
        ]
    )

    cleaned_files = []
    for test_db_path in test_db_patterns:
        if test_db_path.exists():
            try:
                test_db_path.unlink()
                logger.debug(f"Removed test database file: {test_db_path}")
                cleaned_files.append(str(test_db_path))
            except Exception as e:
                logger.error(f"Error removing test database file {test_db_path}: {e}")

    return cleaned_files


class TestGetDatabaseInfo:
    """Test database configuration retrieval."""

    def test_get_database_info_sqlite_default(self):
        """Test getting database info for SQLite without prefix."""
        with patch.dict(
            os.environ,
            {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": TEST_STATIC_DB_NAME},
            clear=True,
        ):
            db_info = get_database_info()

            assert db_info["type"] == "sqlite"
            assert (
                db_info["name"] == TEST_STATIC_DB_NAME
            )  # No prefix applied when called without prefix
            assert db_info["url"].startswith("sqlite:///")
            assert db_info["file_path"] is not None
            assert db_info["file_path"].endswith(f"{TEST_STATIC_DB_NAME}.db")

    def test_get_database_info_sqlite_with_prefix(self):
        """Test getting database info for SQLite with prefix."""
        with patch.dict(
            os.environ,
            {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": TEST_STATIC_DB_BASE_NAME},
            clear=True,
        ):
            db_info = get_database_info("test_prefix")

            assert db_info["type"] == "sqlite"
            assert db_info["name"] == f"test_prefix.{TEST_STATIC_DB_BASE_NAME}"
            assert db_info["url"].startswith("sqlite:///")
            assert db_info["file_path"] is not None
            assert db_info["file_path"].endswith(
                f"test_prefix.{TEST_STATIC_DB_BASE_NAME}.db"
            )

    def test_get_database_info_sqlite_windows_path(self):
        """Test that SQLite URLs always use forward slashes, even on Windows."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = os.path.join(temp_dir, "Users", "Test", "Database")

            with patch.dict(
                os.environ,
                {
                    "DATABASE_TYPE": "sqlite",
                    "DATABASE_NAME": TEST_STATIC_DB_NAME,
                    "DATABASE_PATH": db_path,
                },
                clear=True,
            ):
                db_info = get_database_info()

                assert "sqlite:///" in db_info["url"]
                assert "\\" not in db_info["url"]
                assert "/" in db_info["url"].replace("sqlite:///", "")
                assert db_info["file_path"] is not None

    def test_get_database_info_postgresql(self):
        """Test getting database info for PostgreSQL."""
        env = {
            "DATABASE_TYPE": "postgresql",
            "DATABASE_NAME": TEST_STATIC_DB_NAME,
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "localhost",
            "DATABASE_PORT": "5432",
            "DATABASE_SSL": "disable",
        }

        with patch.dict(os.environ, env, clear=True):
            db_info = get_database_info()

            assert db_info["type"] == "postgresql"
            assert (
                db_info["name"] == TEST_STATIC_DB_NAME
            )  # No prefix applied when called without prefix
            assert (
                db_info["url"]
                == f"postgresql+psycopg://user:pass@localhost:5432/{TEST_STATIC_DB_NAME}"
            )
            assert db_info["file_path"] is None


class TestSqliteRegexSetup:
    """Test SQLite REGEXP function setup."""

    def test_setup_sqlite_for_regex(self):
        """Test SQLite REGEXP function registration."""
        # Create temporary SQLite database
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            db_path = tmp.name

        try:
            # Create engine and setup regex
            engine = create_engine(f"sqlite:///{db_path}")
            setup_sqlite_for_regex(engine)

            # Test the REGEXP function works
            with engine.connect() as conn:
                # Create test table
                conn.execute(text("CREATE TABLE test_table (name TEXT)"))
                conn.execute(text("INSERT INTO test_table VALUES ('hello world')"))
                conn.execute(text("INSERT INTO test_table VALUES ('goodbye moon')"))
                conn.commit()

                # Test regex functionality
                result = conn.execute(
                    text("SELECT name FROM test_table WHERE name REGEXP 'hello.*'")
                )
                matches = result.fetchall()
                assert len(matches) == 1
                assert matches[0][0] == "hello world"

                # Test case sensitivity
                result = conn.execute(
                    text("SELECT name FROM test_table WHERE name REGEXP 'HELLO.*'")
                )
                matches = result.fetchall()
                assert len(matches) == 0  # Should be case sensitive

            # Properly dispose the engine
            engine.dispose()
        finally:
            try:
                os.unlink(db_path)
            except PermissionError:
                pass  # File might still be in use on Windows


class TestDatabaseManager:
    """Test DatabaseManager functionality."""

    @property
    def db_manager(self):
        """Get the singleton DatabaseManager instance."""
        return DatabaseManager.get_instance()

    def test_singleton_behavior(self):
        """Test that DatabaseManager follows singleton pattern."""
        manager1 = self.db_manager
        manager2 = self.db_manager
        assert manager1 is manager2

    def test_create_isolated_instance(self):
        """Test creating isolated DatabaseManager instances."""
        manager1 = DatabaseManager(TEST_STATIC_PREFIX_1)
        manager2 = DatabaseManager(TEST_STATIC_PREFIX_2)

        assert manager1 is not manager2
        assert manager1.db_prefix == TEST_STATIC_PREFIX_1
        assert manager2.db_prefix == TEST_STATIC_PREFIX_2

    def test_init_engine_config_sqlite(self):
        """Test engine configuration initialization for SQLite."""
        with patch.dict(
            os.environ,
            {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": TEST_STATIC_DB_NAME},
            clear=True,
        ):
            manager = DatabaseManager(TEST_STATIC_PREFIX)

            assert manager.DATABASE_TYPE == "sqlite"
            assert manager.DATABASE_NAME == "test.static.db"
            assert manager.DATABASE_URI.startswith("sqlite:///")
            assert manager.PK_TYPE == String
            assert manager.engine_config is not None
            assert manager.async_engine_config is not None

    def test_init_engine_config_postgresql(self):
        """Test engine configuration initialization for PostgreSQL.

        Builds the engine config only; it opens no live Postgres
        connection. It needs the asyncpg and psycopg drivers that the
        postgresql extra pins in requirements.lock.
        """
        env = {
            "DATABASE_TYPE": "postgresql",
            "DATABASE_NAME": "test.static.db",
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "localhost",
            "DATABASE_PORT": "5432",
            "DATABASE_SSL": "disable",
        }

        with patch.dict(os.environ, env, clear=True):
            manager = DatabaseManager("test.static")

            assert manager.DATABASE_TYPE == "postgresql"
            assert manager.DATABASE_NAME == "test.static.db"
            assert (
                manager.DATABASE_URI
                == "postgresql+psycopg://user:pass@localhost:5432/test.static.db"
            )
            from sqlalchemy import UUID

            assert manager.PK_TYPE == UUID

    @pytest.mark.parametrize("database_type", ["mysql", "mariadb", "mssql"])
    def test_a_server_database_url_takes_its_own_scheme(self, database_type):
        """Every non-SQLite type had a postgresql:// URL, so DATABASE_TYPE=mysql
        connected to whatever spoke Postgres on that host and port."""
        env = {
            "DATABASE_TYPE": database_type,
            "DATABASE_NAME": "app",
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "db.example",
            "DATABASE_PORT": "3306",
            "DATABASE_SSL": "disable",
        }
        with patch.dict(os.environ, env, clear=True):
            info = get_database_info()
        assert info["url"] == f"{database_type}://user:pass@db.example:3306/app"

    def test_postgres_urls_name_the_installed_drivers(self, monkeypatch):
        """A bare postgresql:// loads psycopg2, which the postgresql extra does
        not install: the sync URL names psycopg (v3), the async one asyncpg,
        and a bare replica URL is given psycopg too."""
        from sqlalchemy.engine import make_url

        from zephyrex.database.DatabaseManager import _sync_to_async_url

        env = {
            "DATABASE_TYPE": "postgresql",
            "DATABASE_NAME": "app",
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "db.example",
            "DATABASE_PORT": "5432",
            "DATABASE_SSL": "disable",
            "DB_REPLICA_URLS": "postgresql://user:pass@replica.example:5432/app",
            # The pool plan reads no limit from a server that isn't there.
            "DATABASE_MAX_CONNECTIONS": "100",
        }
        with patch.dict(os.environ, env, clear=True):
            sync_url = get_database_info()["url"]
            # A prefix builds the config without the startup connection test.
            manager = DatabaseManager("test.urls")
        assert make_url(sync_url).get_driver_name() == "psycopg"
        assert make_url(_sync_to_async_url(sync_url)).get_driver_name() == "asyncpg"
        assert manager.replica_urls == [
            "postgresql+psycopg://user:pass@replica.example:5432/app"
        ]

    def test_a_socket_directory_host_connects_over_the_socket(self):
        """A DATABASE_HOST that is a directory is a unix socket: the path
        and port go in the query (libpq's and asyncpg's form), so a database
        on the same host is reached without TCP or TLS. DATABASE_SSL stays
        in the URL; libpq has nothing to apply it to on a socket."""
        from sqlalchemy.engine import make_url

        from zephyrex.database.DatabaseManager import _sync_to_async_url

        env = {
            "DATABASE_TYPE": "postgresql",
            "DATABASE_NAME": "app",
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "/var/run/postgresql",
            "DATABASE_PORT": "5432",
            "DATABASE_SSL": "require",
        }
        with patch.dict(os.environ, env, clear=True):
            sync_url = make_url(get_database_info()["url"])
        assert sync_url.host is None
        assert sync_url.database == "app"
        assert dict(sync_url.query) == {
            "host": "/var/run/postgresql",
            "port": "5432",
            "sslmode": "require",
        }
        async_url = make_url(_sync_to_async_url(sync_url.render_as_string(False)))
        assert dict(async_url.query) == {
            "host": "/var/run/postgresql",
            "port": "5432",
            "ssl": "require",
        }

    def test_the_async_url_names_tls_as_asyncpg_does(self):
        """asyncpg takes ``ssl``, not libpq's ``sslmode``: SQLAlchemy passes
        query parameters to asyncpg.connect as keywords, and ``sslmode``
        raised TypeError, so the async engine could not reach a TLS
        database. The mode itself is unchanged."""
        from sqlalchemy.engine import make_url

        from zephyrex.database.DatabaseManager import _sync_to_async_url

        for mode in ("require", "verify-full", "prefer"):
            async_url = make_url(
                _sync_to_async_url(
                    f"postgresql+psycopg://u:p%40ss@db.example:5432/app?sslmode={mode}"
                )
            )
            assert dict(async_url.query) == {"ssl": mode}
            assert async_url.password == "p@ss"
            assert async_url.host == "db.example"
        plain = "postgresql+psycopg://u:p@db.example:5432/app"
        assert _sync_to_async_url(plain) == plain.replace("+psycopg", "+asyncpg")

    @pytest.mark.parametrize(
        "database_type, packages",
        [
            ("mysql", "mysqlclient, aiomysql"),
            ("mariadb", "mysqlclient, aiomysql"),
            ("mssql", "pyodbc, aioodbc"),
            ("postgresql", "psycopg, asyncpg"),
        ],
    )
    def test_a_server_database_without_its_drivers_fails_at_startup(
        self, database_type, packages, monkeypatch
    ):
        """No driver installed: startup refuses and names what to install,
        before any engine is built."""
        import importlib.util

        from zephyrex.database import DatabaseManager as module

        real_find_spec = importlib.util.find_spec
        drivers = {m for m, _ in module._SERVER_DRIVERS[database_type]}
        monkeypatch.setattr(
            module.importlib.util,
            "find_spec",
            lambda name, *a: None if name in drivers else real_find_spec(name, *a),
        )
        env = {
            "DATABASE_TYPE": database_type,
            "DATABASE_NAME": "app",
            "DATABASE_USER": "user",
            "DATABASE_PASSWORD": "pass",
            "DATABASE_HOST": "db.example",
            "DATABASE_PORT": "5432",
            "DATABASE_SSL": "disable",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError) as raised:
                DatabaseManager("test.static")
        assert str(raised.value) == (
            f"DATABASE_TYPE={database_type} is not supported: no driver "
            f"installed (missing {packages})"
        )

    def test_an_unknown_database_type_still_fails_at_startup(self):
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "oracle", "DATABASE_NAME": "app"}, clear=True
        ):
            with pytest.raises(ValueError, match="Unsupported database type: oracle"):
                DatabaseManager("test.static")

    def test_declarative_base_creation(self):
        """Test that declarative base is created properly."""
        manager = DatabaseManager("test.static")

        base1 = manager.Base
        base2 = manager.Base

        assert base1 is base2  # Should return same instance
        assert hasattr(base1, "metadata")

    def test_worker_initialization(self):
        """Test worker initialization process."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Worker should not be initialized initially
            assert not manager._worker_initialized

            # Initialize worker
            manager.init_worker()

            assert manager._worker_initialized
            assert manager.engine is not None
            assert manager.async_engine is not None
            assert manager._session_factory is not None
            assert manager._async_session_factory is not None

    def test_get_session(self):
        """Test getting database sessions."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            session = manager.get_session()
            assert isinstance(session, Session)
            session.close()

    def test_session_context_manager_success(self):
        """Test session context manager with successful operation."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Create a test table
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "test_model",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                },
            )

            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Test successful transaction
            with manager._get_db_session() as session:
                test_obj = TestModel(name="test")
                session.add(test_obj)
                # Should auto-commit on successful exit

            # Verify data was committed
            with manager._get_db_session() as session:
                result = session.query(TestModel).filter_by(name="test").first()
                assert result is not None
                assert result.name == "test"

    def test_session_context_manager_rollback(self):
        """Test session context manager with exception (rollback)."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Create a test table
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "test_model_rollback",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                },
            )

            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Test rollback on exception
            with pytest.raises(ValueError):
                with manager._get_db_session() as session:
                    test_obj = TestModel(name="test_rollback")
                    session.add(test_obj)
                    raise ValueError("Test exception")

            # Verify data was rolled back
            with manager._get_db_session() as session:
                result = (
                    session.query(TestModel).filter_by(name="test_rollback").first()
                )
                assert result is None

    @pytest.mark.asyncio
    async def test_async_session_context_manager(self):
        """Test async session context manager."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Create a test table
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "test_async_model",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                },
            )

            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Test async session
            async with manager._get_async_db_session() as session:
                assert isinstance(session, AsyncSession)
                result = await session.execute(text("SELECT 1"))
                assert result.scalar() == 1

    @pytest.mark.asyncio
    async def test_async_session_rollback(self):
        """Test async session rollback on exception."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            with pytest.raises(ValueError):
                async with manager._get_async_db_session() as session:
                    raise ValueError("Test async exception")

    def test_thread_safety(self):
        """Test thread safety of session management."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Create test table
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "test_thread_model",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                    "thread_id": Column(String(50)),
                },
            )

            # Clean up any existing data
            manager.Base.metadata.drop_all(manager.get_setup_engine())
            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Clean up any existing data from previous test runs
            with manager._get_db_session() as session:
                session.query(TestModel).delete()

            results = []
            results_lock = threading.Lock()

            def worker_function(thread_id):
                """Worker function to test thread isolation."""
                try:
                    with manager._get_db_session() as session:
                        test_obj = TestModel(
                            name=f"test_{thread_id}", thread_id=str(thread_id)
                        )
                        session.add(test_obj)
                        # Simulate some work
                        time.sleep(0.1)
                    with results_lock:
                        results.append(f"success_{thread_id}")
                except Exception as e:
                    with results_lock:
                        results.append(f"error_{thread_id}_{str(e)}")

            # Create multiple threads
            threads = []
            for i in range(5):
                thread = threading.Thread(target=worker_function, args=(i,))
                threads.append(thread)
                thread.start()

            # Wait for all threads to complete
            for thread in threads:
                thread.join()

            # Verify all threads succeeded
            assert len(results) == 5
            for i in range(5):
                assert f"success_{i}" in results

            try:
                # Verify all data was inserted
                with manager._get_db_session() as session:
                    count = session.query(TestModel).count()
                    assert count == 5
            finally:
                # Cleanup after test
                manager.Base.metadata.drop_all(manager.get_setup_engine())

    def test_cleanup_thread(self):
        """Test thread cleanup functionality."""
        with patch.dict(
            os.environ,
            {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"},
            clear=True,
        ):
            manager = DatabaseManager("test.static")

            # Use the internal session context manager to establish thread-local storage
            with manager._get_db_session() as session:
                # This establishes the thread-local session
                pass

            # Verify thread-local session exists
            assert hasattr(manager._thread_local, "session")

            # Cleanup thread
            manager.cleanup_thread()

            # Verify thread-local session is removed
            assert not hasattr(manager._thread_local, "session")

    @pytest.mark.asyncio
    async def test_close_worker(self):
        """Test worker cleanup functionality."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "test_db"}
        ):
            manager = DatabaseManager("test.static")

            # Initialize worker
            manager.init_worker()
            assert manager._worker_initialized

            # Close worker
            await manager.close_worker()
            assert not manager._worker_initialized


class TestDatabaseOperations:
    """Test actual database operations."""

    def test_database_crud_operations(self):
        """Test Create, Read, Update, Delete operations."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": CRUD_TEST_DB_NAME}
        ):
            manager = DatabaseManager(TEST_STATIC_PREFIX)

            # Define test model
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "crud_test_model",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                    "value": Column(Integer),
                },
            )

            # Create tables
            manager.Base.metadata.create_all(manager.get_setup_engine())

            # CREATE
            with manager._get_db_session() as session:
                obj = TestModel(name="test_create", value=100)
                session.add(obj)

            # READ
            with manager._get_db_session() as session:
                result = session.query(TestModel).filter_by(name="test_create").first()
                assert result is not None
                assert result.name == "test_create"
                assert result.value == 100
                obj_id = result.id

            # UPDATE
            with manager._get_db_session() as session:
                obj = session.query(TestModel).filter_by(id=obj_id).first()
                obj.value = 200

            # Verify UPDATE
            with manager._get_db_session() as session:
                result = session.query(TestModel).filter_by(id=obj_id).first()
                assert result.value == 200

            # DELETE
            with manager._get_db_session() as session:
                obj = session.query(TestModel).filter_by(id=obj_id).first()
                session.delete(obj)

            # Verify DELETE
            with manager._get_db_session() as session:
                result = session.query(TestModel).filter_by(id=obj_id).first()
                assert result is None

    def test_sqlite_regex_functionality(self):
        """Test SQLite REGEXP functionality in real database operations."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": REGEX_TEST_DB_NAME}
        ):
            manager = DatabaseManager(TEST_STATIC_PREFIX)

            # Define test model
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "regex_test_model",
                    "id": Column(Integer, primary_key=True),
                    "email": Column(String(100)),
                },
            )

            # Clean up any existing data
            manager.Base.metadata.drop_all(manager.get_setup_engine())
            # Create tables
            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Clean up any existing data from previous test runs
            with manager._get_db_session() as session:
                session.query(TestModel).delete()

            # Insert test data
            with manager._get_db_session() as session:
                emails = [
                    "user@example.com",
                    "admin@test.org",
                    "invalid.email",
                    "another@domain.net",
                ]
                for email in emails:
                    obj = TestModel(email=email)
                    session.add(obj)

            # Test REGEXP functionality
            with manager._get_db_session() as session:
                # Find valid email addresses
                valid_emails = session.execute(
                    text(
                        "SELECT email FROM regex_test_model WHERE email REGEXP '^[^@]+@[^@]+\\.[^@]+$'"
                    )
                ).fetchall()

                valid_email_list = [row[0] for row in valid_emails]
                assert len(valid_email_list) == 3
                assert "user@example.com" in valid_email_list
                assert "admin@test.org" in valid_email_list
                assert "another@domain.net" in valid_email_list
                assert "invalid.email" not in valid_email_list


class TestErrorHandling:
    """Test error handling scenarios."""

    def test_invalid_database_configuration(self):
        """Test handling of invalid database configuration."""
        with patch.dict(os.environ, {"DATABASE_TYPE": "invalid_type"}):
            with pytest.raises(Exception):
                manager = DatabaseManager("test.static")


class TestEnumeration:
    """Test Operation enumeration."""

    def test_operation_enum_values(self):
        """Test that Operation enum has expected values."""
        assert Operation.CREATE is not None
        assert Operation.READ is not None
        assert Operation.UPDATE is not None
        assert Operation.DELETE is not None

        # Test enum names
        assert Operation.CREATE.name == "CREATE"
        assert Operation.READ.name == "READ"
        assert Operation.UPDATE.name == "UPDATE"
        assert Operation.DELETE.name == "DELETE"


class TestDatabaseFileHandling:
    """Test database file handling for SQLite."""

    def test_sqlite_file_creation(self):
        """Test that SQLite database files are created properly."""
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(
                os.environ,
                {
                    "DATABASE_TYPE": "sqlite",
                    "DATABASE_NAME": "file_test",
                    "DATABASE_PATH": temp_dir,
                },
            ):
                manager = DatabaseManager("test.static")

                try:
                    # Verify database file was created
                    db_file_path = Path(manager.DATABASE_URI.replace("sqlite:///", ""))
                    assert db_file_path.exists()
                    assert db_file_path.name == "test.static.file_test.db"
                finally:
                    # Properly dispose of setup engine to release file handles
                    if manager._setup_engine:
                        manager._setup_engine.dispose()

    def test_sqlite_directory_creation(self):
        """Test that SQLite database directories are created if they don't exist."""
        with tempfile.TemporaryDirectory() as temp_dir:
            new_db_path = Path(temp_dir) / "new_subdir" / "another_subdir"

            with patch.dict(
                os.environ,
                {
                    "DATABASE_TYPE": "sqlite",
                    "DATABASE_NAME": "dir_test",
                    "DATABASE_PATH": str(new_db_path),
                },
            ):
                manager = DatabaseManager("test.static")

                try:
                    # Verify directory was created
                    assert new_db_path.exists()
                    assert new_db_path.is_dir()

                    # Verify database file was created in the new directory
                    db_file = new_db_path / "test.static.dir_test.db"
                    assert db_file.exists()
                finally:
                    # Properly dispose of setup engine to release file handles
                    if manager._setup_engine:
                        manager._setup_engine.dispose()


@pytest.mark.asyncio
class TestAsyncOperations:
    """Test asynchronous database operations."""

    async def test_async_database_operations(self):
        """Test async database operations with real data."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "async_test"}
        ):
            manager = DatabaseManager("test.static")

            # Define test model
            TestModel = type(
                "TestModel",
                (manager.Base,),
                {
                    "__tablename__": "async_test_model",
                    "id": Column(Integer, primary_key=True),
                    "name": Column(String(50)),
                    "created_at": Column(String(50)),
                },
            )

            # Create tables
            manager.Base.metadata.create_all(manager.get_setup_engine())

            # Test async operations
            async with manager._get_async_db_session() as session:
                # Insert data
                await session.execute(
                    text(
                        "INSERT INTO async_test_model (name, created_at) VALUES (:name, :created_at)"
                    ),
                    {"name": "async_test", "created_at": str(datetime.now())},
                )

                # Query data
                result = await session.execute(
                    text(
                        "SELECT name, created_at FROM async_test_model WHERE name = :name"
                    ),
                    {"name": "async_test"},
                )
                row = result.fetchone()

                assert row is not None
                assert row[0] == "async_test"
                assert row[1] is not None

    async def test_async_transaction_handling(self):
        """Test async transaction commit and rollback."""
        with patch.dict(
            os.environ, {"DATABASE_TYPE": "sqlite", "DATABASE_NAME": "async_trans_test"}
        ):
            manager = DatabaseManager("test.static")

            # Create test table
            async with manager._get_async_db_session() as session:
                await session.execute(
                    text(
                        "CREATE TABLE IF NOT EXISTS async_trans_test (id INTEGER PRIMARY KEY, value TEXT)"
                    )
                )

            # Test successful transaction (auto-commit)
            async with manager._get_async_db_session() as session:
                await session.execute(
                    text("INSERT INTO async_trans_test (value) VALUES (:value)"),
                    {"value": "committed"},
                )

            # Verify commit worked
            async with manager._get_async_db_session() as session:
                result = await session.execute(
                    text("SELECT value FROM async_trans_test WHERE value = :value"),
                    {"value": "committed"},
                )
                assert result.fetchone() is not None

            # Test failed transaction (rollback)
            with pytest.raises(ValueError):
                async with manager._get_async_db_session() as session:
                    await session.execute(
                        text("INSERT INTO async_trans_test (value) VALUES (:value)"),
                        {"value": "rolled_back"},
                    )
                    raise ValueError("Test rollback")

            # Verify rollback worked
            async with manager._get_async_db_session() as session:
                result = await session.execute(
                    text("SELECT value FROM async_trans_test WHERE value = :value"),
                    {"value": "rolled_back"},
                )
                assert result.fetchone() is None


def test_a_test_run_keeps_its_databases_to_itself():
    """Test database names are fixed per extension and worker, so in the
    shared temp dir a run reopened an earlier run's file and inherited its
    rows (an OAuth identity a previous run linked to ROOT failed a check
    that none exists). Each run's files live in a directory of its own."""
    if os.environ.get("DATABASE_TYPE", "sqlite") != "sqlite":
        pytest.skip("a server database has no file in the run directory")
    run_dir = Path(os.environ["ZEPHYREX_TEST_RUN_DIR"])
    assert run_dir.is_dir()
    assert run_dir != Path(tempfile.gettempdir())
    file_path = Path(get_database_info("test.run_dir_probe")["file_path"])
    assert file_path.parent == run_dir

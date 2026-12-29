# Database Management

## Overview
The database management system provides enterprise-grade database operations through `DatabaseManager.py` - a thread-safe database manager that handles multi-process database operations, automatic transaction management, connection pooling, and comprehensive session handling with support for multiple database backends.

## Core Components

### DatabaseManager (`DatabaseManager.py`)
Thread-safe database manager with configurable database prefixes and consolidated database configuration.

**Key Features:**
- Engine configuration with lazy worker initialization
- Automatic transaction management with commit-on-success/rollback-on-exception
- Both synchronous and asynchronous session support
- Connection pooling with configurable limits
- Thread-local session storage with proper cleanup
- Database-specific declarative base management
- Isolated instance creation for testing with prefixes
- SQLite optimizations with WAL mode and regex support
- WeakSet session tracking for automatic cleanup
- Support for custom database prefixes (e.g., "test", "test.payment")

**Usage:**
```python
# Create instance with optional prefix
db_manager = DatabaseManager(db_prefix="test", test_connection=True)

# Initialize engine configuration
db_manager.init_engine_config(db_prefix="test", test_connection=True)

# Worker initialization (lazy)
db_manager.init_worker()

# Use as FastAPI dependency with context manager
@router.get("/")
def endpoint(db: Session = Depends(db_manager.get_db)):
    # Auto-commit/rollback handling
    pass

# Manual transaction control
with db_manager.get_db(auto_commit=False) as db:
    # Manual transaction management
    db.commit()

# Get raw session (requires manual cleanup)
session = db_manager.get_session()
# ... use session
session.close()

# Access database-specific declarative base
Base = db_manager.Base
```

### Database Configuration (`DatabaseManager.py`)
Consolidated database connectivity and engine setup. SQLite is the production-ready default — the only backend with a passing engine-config test. PostgreSQL/MariaDB/MSSQL/Vector engine-config branches exist and are wired through `init_engine_config`, but the Postgres path is gated by driver pinning (asyncpg/psycopg), CI provisioning of a live Postgres, and the corresponding Big-O / migration tests; the multi-DB claim is honest only after those land. Postgres-specific primitives (Row-Level Security for tenant isolation, `pg_advisory_lock` as the default `AdvisoryLock` backend, `UPDATE ... RETURNING` distributed-counter semantics) are gated on the Postgres path landing first.

**Backend Status:**
- SQLite (production-ready default; regex support, WAL mode optimization, aiosqlite async support)
- PostgreSQL (engine-config branch present; driver pinning + live-CI gating in progress; required for RLS, advisory locks, distributed counters)
- MySQL (with aiomysql async support)
- MariaDB (with aiomysql async support)
- MSSQL (with aioodbc async support)

**Key Functions:**
- `get_database_info()`: Centralized database configuration
- `setup_sqlite_for_regex()`: SQLite regex function registration
- `setup_sqlite_for_concurrency()`: SQLite WAL mode and optimizations
- `db_name_to_path()`: Database name to file path conversion

**Features:**
- Dynamic database configuration from environment variables
- Connection pooling (20 pool size, 30 max overflow for PostgreSQL)
- Automatic SQLite database file creation
- Database-specific declarative base management
- Thread-safe session management with automatic cleanup

### Session Management
**Session Factory Configuration:**
- Autocommit: False
- Autoflush: False
- Expire on commit: False
- Thread-local session storage with cleanup_thread() method
- WeakSet tracking for active sessions
- Thread-safe session management with RLock

**Transaction Patterns:**
- Context managers for automatic cleanup
- Exception-safe rollback handling
- Automatic commit on success, rollback on exception
- Support for manual transaction control
- Thread-local session cleanup via cleanup_thread()

**Plain reads without a transaction (`LazyBegin.py`):** on PostgreSQL with psycopg 3 at READ COMMITTED, the sync session factories (primary and replicas) bind to the engine in AUTOCOMMIT and begin a transaction lazily. A plain compiled `SELECT` runs alone, one round trip, where it used to cost `BEGIN`, the `SELECT` and a `ROLLBACK` at close. Before anything else, `BEGIN` is sent first: a flush, any `text()` or driver-level statement (advisory locks, `SAVEPOINT`, tenant `set_config(..., true)`), a `WITH` query, a `FOR UPDATE`/`SHARE` or streamed read. From then on, the session's statements run in that transaction until its commit or rollback, which psycopg sends because it follows the server's transaction state. Reads lose nothing: at READ COMMITTED every statement takes its own snapshot anyway. A unit of work keeps the plain engine and its one transaction. Untouched: SQLite, psycopg2, the async engine, and any other isolation level. `DATABASE_LAZY_BEGIN=false` turns it off.

**Unit of work (`unit_of_work()`):** a context manager yielding a `UnitOfWork` (`database/UnitOfWork.py`) that makes several manager writes one transaction: committed when the block exits cleanly, rolled back (and re-raised) when it raises. While it is open, every sync session (`get_session`, `_get_db_session`, and `manager.db`, which returns the unit's session for that manager whenever the manager was made) binds to one primary connection, joining with `join_transaction_mode="create_savepoint"` so a manager's own `commit()` releases only a savepoint and later reads in the unit see the writes. Reads never go to a replica inside a unit, and a unit that wrote marks the request `primary_write_seen`. A unit opened inside another is a SAVEPOINT: if its block raises, its writes roll back and the outer unit carries on when the caller catches the error; only the outermost commits. The unit lives in a context variable and belongs to the thread that opened it (a session requested from another thread raises). The exception is work the sync→async bridge (`_cache_sync_run`) drives while its caller waits for the end: run on the caller's thread, or on the bridge's worker with no timeout. The unit is lent to that work (`UnitOfWork.lent_units`), so its sessions, and those of threads it hands work to with a copied context, join the unit from any thread. This is how an eraser can await an ability inside its unit. The loan ends when the bridge returns. A bridge with a timeout lends nothing, and its work runs outside the unit. Async sessions cannot join, so asking for one while a unit is open raises. AFTER hooks, and `unit.after_commit(fn)` callbacks, run in order after the outermost commit; a rollback drops them (`unit.dropped`), and one that fails after the commit is logged as an error and can't undo it. A unit left open when its HTTP request ends is rolled back and logged as an ERROR, never committed. A unit open longer than `DATABASE_UNIT_OF_WORK_WARN_SECONDS` logs a warning.

**Rollback scope (`rollback_scope()`):** a unit of work that always rolls back, yielding a `RollbackScope`. It is held on the database manager rather than in a context variable, so sessions opened on any thread join it (the admin CLI drives the app through a client on another thread). Even when the body raises, its outer transaction is rolled back on exit. On SQLite the connection goes into driver autocommit and `BEGIN` is emitted explicitly (pysqlite doesn't begin it), and its isolation level is restored afterwards. An open scope wins over replica routing. Scopes don't nest, and one can't open inside a unit of work (`RuntimeError`); a unit opened inside a scope is a savepoint of it and rolls back with it. Async sessions aren't covered. Managers skip AFTER hooks while it is open, recording each as `Manager.method: hook` in `scope.skipped_hooks`. Used by the admin CLI's `--dry-run` (`cli/CLI.md`).

### Isolated Instance Support
**Testing and Multi-Database Support:**
```python
# Create isolated instance for testing
test_db = DatabaseManager(
    db_prefix="test.payment",
    test_connection=False  # Skip connection test during setup
)

# Access database properties
print(test_db.DATABASE_TYPE)    # Database type
print(test_db.DATABASE_NAME)    # Database name with prefix
print(test_db.DATABASE_URI)     # Full connection string
print(test_db.PK_TYPE)          # Primary key type (String/UUID)

# Use isolated instance
with test_db.get_db() as db:
    # Operations on test database
    pass
```

**Benefits:**
- Independent database instances for testing
- Isolated transaction scopes and declarative bases
- Configurable database prefixes with nesting prevention
- Connection testing can be disabled for setup
- Database-specific primary key type handling

## Multi-Database Support

### Configuration
Database type determined by `DATABASE_TYPE` environment variable:
- `sqlite`: Local SQLite database with optimizations
- `postgresql`: PostgreSQL with asyncpg support
- `mysql`: MySQL/MariaDB support
- `mssql`: Microsoft SQL Server support

### Connection Strings
- **SQLite**: `sqlite:///path/to/database.db` (always uses forward slashes, even on Windows)
- **SQLite Async**: `sqlite+aiosqlite:///path/to/database.db`
- **PostgreSQL**: `postgresql+psycopg://user:pass@host:port/dbname` (psycopg v3, which the `postgresql` extra installs; a bare `postgresql://` in `DB_REPLICA_URLS` is given the same driver)
- **PostgreSQL Async**: `postgresql+asyncpg://user:pass@host:port/dbname`
- **MySQL**: `mysql://user:pass@host:port/dbname`
- **MySQL Async**: `mysql+aiomysql://user:pass@host:port/dbname`
- **MariaDB**: `mariadb://user:pass@host:port/dbname`
- **MariaDB Async**: `mariadb+aiomysql://user:pass@host:port/dbname`
- **MSSQL**: `mssql://user:pass@host:port/dbname`
- **MSSQL Async**: `mssql+aioodbc://user:pass@host:port/dbname`

### Environment Variables
- `DATABASE_TYPE`: Database type (sqlite/postgresql/mysql/mssql)
- `DATABASE_NAME`: Database name
- `DATABASE_PATH`: SQLite file path (defaults to current directory)
- `DATABASE_USER`: Database username (PostgreSQL/MySQL/MSSQL)
- `DATABASE_PASSWORD`: Database password
- `DATABASE_HOST`: Database host. A path (one starting with `/`, e.g. `/var/run/postgresql`) is PostgreSQL's unix socket directory: use it when the database runs on the same host. Each query then skips TCP and TLS (about 20–30 µs less per query than TLS over loopback, and a connect about 9 ms faster, measured on PostgreSQL 17). `DATABASE_SSL` can stay `require`: libpq has no TLS to apply on a socket. `DATABASE_PORT` names the socket file.
- `DATABASE_PORT`: Database port
- `DATABASE_SSL`: SSL mode for PostgreSQL
- `DATABASE_UNIT_OF_WORK_WARN_SECONDS`: a unit of work open longer than this (default 5) logs a warning when it ends
- `DATABASE_LAZY_BEGIN`: `false` makes every PostgreSQL session read begin a transaction again (default `true`, see *Plain reads without a transaction*)
- `DATABASE_POOL_SIZE`, `DATABASE_POOL_MAX_OVERFLOW`, `DATABASE_POOL_SHARE`, `DATABASE_MAX_CONNECTIONS`, `DATABASE_POOL_LEAK_SECONDS`, `DATABASE_SLOW_QUERY_SECONDS`: see *Connection pools*
- `DATABASE_POOL_LIFO`: every server database pool (sync and async, primary and replicas) hands out the connection returned most recently, so a few connections stay warm and the rest idle (default `true`; `false` restores FIFO). A cold PostgreSQL connection plans a query far slower than a warm one: an indexed join took 8 ms the first time and 0.37 ms after (Zephyrex RPG, dev). `database/PoolReuse.py`
- `DATABASE_PREPARE_THRESHOLD`: how many times a statement runs on one psycopg connection before psycopg prepares it (unset: psycopg's 5; `0` prepares at once). A prepared statement on its generic plan skips planning (0.02–0.04 ms). `none` never prepares: set it behind a pooler that can't keep prepared statements across its server connections, which is pgbouncer before 1.21, or 1.21+ in transaction mode without `max_prepared_statements`. The asyncpg engine keeps its own statement cache.
- `DATABASE_JIT`: PostgreSQL's JIT on the framework's connections, sync and async (default `off`; `on`; `server` keeps the server's setting). JIT compiles a query whose plan cost passes `jit_above_cost` (100000 by default), and compiling took 45–105 ms a statement where the framework's reads ran in 0.1–55 ms. On PostgreSQL 17 with 10000 rows a table, no framework read came near the threshold (the highest cost was 5945), so JIT fires only on much bigger tables or a misestimate, and then the request pays for it (`Latency_bench_test`, `BENCH_SECTIONS=jit`).

A server type whose drivers aren't installed fails at startup, naming the package to install (`require_database_type`).

### Connection pools

**Sizing (`PoolSizing.py`).** Leave the sizes unset on a server database: at boot each worker reads the server's connection limit, keeps `DATABASE_POOL_SHARE` of it (default 0.8) for this app, and splits that over `UVICORN_WORKERS` and the sync and async engines, at most 20 + 30 overflow each.

| Deployment | Settings |
|---|---|
| One app on its own database server | None |
| Several apps on one server | `DATABASE_POOL_SHARE` in each, adding up to less than 1 |
| A pooler in front (pgbouncer) | `DATABASE_MAX_CONNECTIONS`: the client connections the pooler gives this app |
| Fixed sizes | `DATABASE_POOL_SIZE`, `DATABASE_POOL_MAX_OVERFLOW`, per engine and per worker; the boot log warns when they can exceed the server's limit |
| SQLite | None; always 10 + 20 |

Each read replica gets pools of the same size as the primary's, against its own server.

**Monitoring (`PoolMonitor.py`).** Each worker reports its pools to the metrics backend (the `observability` extension's `METRICS_BACKEND`), labelled `pool`: `primary`, `primary_async`, `replica_1`, `replica_1_async` and so on, numbered as in `DB_REPLICA_URLS`.

| Metric | Meaning |
|---|---|
| `database_pool_size` | Connections the pool may hold open |
| `database_pool_capacity` | The same plus its overflow: at this many in use, the next request waits |
| `database_pool_in_use` | Checked out now |
| `database_pool_idle` | Open and waiting |
| `database_pool_longest_held_seconds` | Age of the oldest checkout |
| `database_pool_leaks_total` | Checkouts reported as possible leaks |
| `permission_filter_cache_entries`, `_capacity` | Built permission filters the worker keeps, and the most it keeps (no `pool` label) |
| `permission_filter_cache_hits`, `_misses`, `_evictions` | Running totals since the worker started; many evictions mean more requesters and tables than the cache holds |

A connection out longer than `DATABASE_POOL_LEAK_SECONDS` (default 60; `0` turns it off) is logged once, with the file and line that took it, or `unknown` for most async checkouts. The numbers are refreshed by every `/metrics` scrape, and by a checkout at most every 15 seconds. With several workers, a scrape shows the worker that answered it.

**Slow queries (`SlowQueries.py`).** Off by default. `DATABASE_SLOW_QUERY_SECONDS` (such as `0.5`) turns it on and says what counts as slow. A slow statement is logged with the file and line that ran it, without its bound values, once a minute at most for the same statement. A value written into hand-made SQL text is part of the statement and is logged. The numbers go to the same metrics backend, labelled `pool`:

| Metric | Meaning |
|---|---|
| `database_query_seconds` | How long each statement took, until the database answered (histogram) |
| `database_slow_queries_total` | Statements at or over the setting |
| `database_connection_wait_seconds` | How long each checkout waited for a connection, opening one included (histogram; not on SQLite). A wait that ended in a pool timeout isn't in it: it fails with its own error |
| `database_slow_connection_waits_total` | Waits at or over the setting |

### Orphaned records

`zephyrex orphans` (`OrphanReport.py`) lists, for every foreign key of the loaded models, how many live records point to a record that is gone or soft-deleted, with a few ids of each. It changes nothing. A column that points at another extension's table carries no foreign key, so it isn't checked. It reads every referencing table in full: on a large database, run it at a quiet hour.

### Database Properties
Each `DatabaseManager` instance provides access to:
- `Base`: Database-specific declarative base
- `DATABASE_TYPE`: Current database type
- `DATABASE_NAME`: Current database name
- `DATABASE_URI`: Full database connection string
- `PK_TYPE`: Primary key type (String for SQLite, UUID for others)

## SQLite Optimizations

### Regex Support
Built-in regex support for SQLite databases:
```sql
SELECT * FROM users WHERE email REGEXP '^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$';
```

### Concurrency Optimizations
- **WAL Mode**: Write-Ahead Logging for better concurrent access
- **Busy Timeout**: 30-second timeout for database locks
- **Synchronous Mode**: NORMAL mode for optimal WAL performance
- **Foreign Keys**: Automatic enforcement of foreign key constraints
- **Cache Size**: 64MB cache for improved performance

### Connection Management
- Thread-safe connection handling
- Automatic pragma configuration on connection
- Proper Windows path handling
- Connection health monitoring

## Testing Support

### Isolated Test Databases
```python
# Automatic test database creation
test_manager = DatabaseManager(
    db_prefix="test.integration",
    test_connection=False  # Skip connection test during setup
)

# Use in tests
def test_database_operations():
    with test_manager.get_db() as db:
        # Test operations
        pass
```

**Features:**
- Automatic test database creation with prefixes
- Isolated test database environments
- Connection pooling optimized for testing
- Thread-safe test execution with proper synchronization
- Thread-safe results collection in multi-threaded tests
- Per-thread session isolation with thread-local storage

### Database Prefixes
Support for database name prefixes to create isolated environments:
- `test`: Creates `test.database_name`
- `test.integration`: Creates `test.integration.database_name`
- `test.migration`: Creates `test.migration.database_name`

**Prefix Nesting Prevention:**
The `get_database_info()` function automatically prevents double-prefixing. If the database name already starts with the requested prefix, it won't be applied again. For example:
- Request prefix `test` on `my_db` → `test.my_db`
- Request prefix `test` on `test.my_db` → `test.my_db` (no double-prefix)

This ensures that nested calls or re-initialization don't create invalid database names like `test.test.database_name`.

## Performance Considerations

### Connection Pooling
- **PostgreSQL**: 20 pool size, 30 max overflow
- **SQLite**: 10 pool size, 20 max overflow (with `check_same_thread=False` and 30s timeout)
- Pre-ping health checks for connection validation
- Pool recycling every 3600 seconds

### Session Management
- Thread-local session storage
- Lazy worker initialization
- Automatic session cleanup
- Context manager support for proper resource management

### Memory Management
- Efficient connection reuse
- Proper session disposal
- Thread-local storage cleanup
- Engine disposal on shutdown

## Error Handling

### Automatic Recovery
- Automatic rollback on exceptions
- Connection health monitoring with pre-ping
- Graceful degradation for connection failures
- Comprehensive logging for debugging

### Transaction Safety
- Context manager exception handling
- Automatic session cleanup on errors
- Thread-safe error propagation
- Proper resource disposal

## Advanced Features

### Async Support
```python
# Async database operations
@router.get("/")
async def async_endpoint(db: AsyncSession = Depends(db_manager.get_async_db)):
    result = await db.execute(select(User))
    return result.scalars().all()
```

### Worker Management
- Parent/worker process separation
- Lazy worker initialization
- Proper cleanup on worker shutdown
- Thread-safe worker management

### Database Metadata
- Database-specific configuration access
- Runtime database type detection
- Connection string management
- Primary key type determination

## Migrations

### Alembic Integration
Schema changes managed via Alembic migrations:
- Core migrations: `src/database/migrations/versions/`
- Extension migrations: `extensions/{name}/migrations/versions/`

### Extension Migrations
Each extension has isolated migrations folder scaffolded by Alembic. Use the `--extension` flag with the Migration.py CLI:
```bash
# Generate extension migration
python -m database.migrations.Migration revision --extension my_extension -m "description"

# Upgrade a specific extension
python -m database.migrations.Migration upgrade --extension my_extension

# Upgrade core and all extensions
python -m database.migrations.Migration upgrade --all
```

**Resolution Order:**
1. All core migrations (dependency order)
2. All extension migrations (extension dependency order)
3. Non-conflicting when resolved sequentially

**Structure:**
```
extensions/my_extension/
├── BLL_*.py              # Extension business logic models
└── migrations/
    └── versions/
        └── xxx_initial.py  # Migration files
```

Note: The `env.py` and `script.py.mako` files are temporarily copied from core migrations during extension migration operations and cleaned up afterward.

**@extension_model Fields:**
- Fields injected via `@extension_model` require manual migration creation
- Use Alembic autogenerate to detect extended fields
- Migrations applied in extension dependency order

This consolidated approach provides a robust, scalable database management system that supports multiple database types while maintaining thread safety, performance, and proper resource management.

## Backup, Restore, Point-in-Time Recovery

Each table declares `backup_class: ClassVar[BackupClass]`: `critical` (data loss unacceptable; nightly snapshots plus continuous WAL archiving), `recoverable` (recoverable from upstream federation; nightly snapshots only), `ephemeral` (cache, session, sticky-routing state; excluded from backups). A scheduled `BackupService` runs nightly and drives the underlying engine's snapshot/dump command (`pg_dump` for Postgres) into a configured `BackupTarget`, an abstract destination. The framework ships one implementation, `LocalFilesystemBackupTarget`; a deployment that archives to its own object storage supplies its own `BackupTarget`. PITR is supported for engines with WAL streaming via a separate continuous-archive job.

A monthly automated CI job restores the latest backup into a scratch DB, runs a smoke test, and discards. Restore drills run on isolated infrastructure, not against the live DB. RTO/RPO targets are declared per deployment and tracked as `backup_age_seconds` and `last_successful_restore_drill_age_seconds` metrics. A documented runbook describes the manual restore procedure.

Outbox entries past their deadline are marked DLQ on restore rather than re-fired, since the upstream may have already processed them. Quota counters are restored as-of backup time with the documented over-count window — the gap between backup and restore can produce a small over-count that is acknowledged rather than silently masked.

## Zero-Downtime Migrations

Every migration is split into two logical phases. **Expand** adds new structure while leaving the old structure in place so both old and new versions of the application run cleanly against the post-expand DB during a rolling deploy. **Contract** removes the old structure only after the new version has fully rolled out and the old version has been retired.

Invariants the framework enforces at migration generation:

- NOT NULL columns added by `@extension_model` must declare a default, so v1 inserts continue to succeed.
- Column drops are gated by a `removed_in: str` declaration that the migration generator turns into a separate contract migration in a later release.
- FK additions are split into "add column with FK" (expand) and "set NOT NULL on the FK" (contract).

A startup check rejects a migration that violates these invariants. The expand/contract split mirrors the standard pattern from Liquibase, gh-ost, and Postgres operational guides; the framework extends Alembic templates to emit a stub for the contract migration in the next release.
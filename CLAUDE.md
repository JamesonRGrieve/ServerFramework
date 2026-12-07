# Claude Code Instructions — zephyrex (server)

Extensible Python (FastAPI) server framework. Installable via `pip install zephyrex` (PyPI). Consumer projects define extensions in a separate directory and boot via `zephyrex.run()`.

**PyPI package:** `zephyrex` v0.0.1
**Import:** `from zephyrex import run, instance`

## Stack Standards

Read **before your first edit**:

- SOP *Stack Standards → Python* — Python language, typing, formatting, testing, packaging, pre-commit

---

## Architecture

```
src/zephyrex/
  app.py                App bootstrap, instance(), build_app()
  cli/                  CLI: server commands (run, migrate, bootstrap, version) and the admin CLI (cli/CLI.md)
  __init__.py           Public facade: run(), instance(), set_extensions_root()
  logic/                Business logic managers (BLL_Auth, BLL_Providers, AbstractLogicManager)
  endpoints/            REST endpoints, AbstractEPTest
  database/             SQLAlchemy ORM, migrations, seeding, read replicas
  extensions/           Pluggable extensions (auth, billing, calendar, contacts, genealogy, etc.)
  lib/                  Utilities (Environment, Pydantic, ContentNegotiation, etc.)
  sdk/                  Auto-generated client SDK
```

### Consumer Pattern

```python
from zephyrex import run
run(extensions="my_ext", extensions_path="./extensions", port=2000)
```

### Extension System

In-framework extensions, each self-contained with its own models, BLL, endpoints, tests, and migrations. Extensions loaded dynamically via `APP_EXTENSIONS` env var or `extensions=` parameter.

---

## Commands

```bash
pip install -e ".[dev]"
pytest                        # Full suite (xdist)
black --check src/
MYPYPATH=src mypy -p zephyrex --ignore-missing-imports
python -m zephyrex run        # Boot server on port 1996
```

Run mypy by package name rooted at `src`. `mypy src/zephyrex/` names the
files by bare module (the package directories have no `__init__.py`), so
every `zephyrex.*` import resolves to `Any` and real errors disappear.

Builds (the full suite, whole-package mypy, a hooked commit) run on the
backup build runner, never on the desktop: SOP *Agent Session Tooling →
Build runner for heavy gates*.

## Quality Gates

- **Tests:** full suite green; the collected-test floor is ratcheted in `.ratchet-baseline.json` (a metric the ratchet cannot measure fails the commit)
- **Mypy:** 0 errors, unused `# type: ignore` comments rejected (`warn_unused_ignores`)
- **Black:** 0 violations
- **Pre-commit hook:** tests + mypy ratchet + black check

## Companion Client

The `zephyrex` npm package (client-framework repo) provides the frontend. Client extensions match server extensions 1:1 by name. Consumer apps install both:

```bash
pip install zephyrex          # Server
npm install zephyrex          # Client
```

---

## Repo-Specific Notes

- Tests live co-located (`*_test.py` beside the module they test)
- Extension tests follow `EXT.Test.md` and `PRV.Test.md` patterns
- Migrations per-extension, ordered by `MigrationOrdering.py`
- Blocking/non-blocking hooks via `hook_bll` (Items 21/22/41)
- A test that walks the app's routes takes them from `iter_route_contexts` (use `context.path` for the full path): `app.routes` holds the included routers, not their routes, so a walk over it reaches nothing and passes vacuously. Every walk asserts it reached named routes
- A lookup run as ROOT (`requester_id=env("ROOT_ID")`) skips soft-deleted rows like any other requester; pass `include_deleted=True` only where a tombstone is genuinely wanted (admin listings, retention, restore). An existing hand-written `db.deleted_at.is_(None)` filter stays correct

## License

AGPL-3.0-or-later. SPDX header on every source file.

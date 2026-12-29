# Admin CLI (`zephyrex`)

One console script (`zephyrex`, also `python -m zephyrex`) for the server commands and the admin commands an agent or script runs on a server's CT to read or change data directly, like Frappe's `bench` or Nextcloud's `occ`.

## Layout

| File | Holds |
|---|---|
| `OpenAPI.py` | `zephyrex openapi [--out PATH]`: the OpenAPI document of an app with every in-framework extension, booted on SQLite in a temporary directory with no seeding, migrations or Valkey (no network), written as JSON with sorted keys, a two-space indent and no `servers`. Two runs at one commit are byte-identical (`OpenAPI_test`); the push gate publishes it as `openapi-<sha>.json`. |
| `__init__.py` | `main(argv, *, app, stdin, stdout, stderr)`: builds the parser, dispatches server commands (`run`, `migrate`, `bootstrap`, `version`, `openapi`) as before, and admin commands through `Context.execute`. `_boot` boots the app for admin commands. |
| `Context.py` | `ExitCode`, `CLIError`, `Command`, `CommandGroup`, `CommandContext`, `global_options`, `execute`, dry runs, audit rows, shared-cache clearing, output. |
| `Records.py` | `models`, and `record list/get/create/update/delete`, in-process and over `--remote`. |
| `Admin.py` | The curated groups: `user`, `team`, `role`, `extension`, `cache`, and `seed`. |
| `Remote.py` | `RemoteClient`: REST calls with the root key. |
| `Extensions.py` | Mounts each loaded extension's `CLI_<Name>.py`. |

## Commands

- `models`: every loaded model with a manager, by wire name (`user_team`, `api_key`).
- `record list <model> [--filter F=V]… [--search JSON] [--fields] [--include] [--sort-by] [--sort-order] [--limit] [--offset] [--include-deleted]`. Soft-deleted rows are hidden unless `--include-deleted`; ROOT would otherwise see them.
- `record get <model> <id>`: `{record, etag}`.
- `record create <model> --data JSON|-`; or many: `record create <model> --file PATH|- [--stop-on-error]`, where the file is a JSON array or JSON Lines (one object per line). Each record is attempted and reported (`{created, failed, skipped, results: [{index, outcome, id | status_code, error}]}`), as a plural POST reports them. Any failure exits with the first failure's code, with the report in `error.detail`; the records that succeeded stay. It is not one transaction (AFTER hooks such as mail and broadcasts would fire for records that then roll back), so validate a whole file first with `--dry-run`. Over `--remote` it sends plural POSTs of at most 100 records (`MAX_BATCH_SIZE`), keyed `<model>s` (`--plural-key` to override), and merges their per-item results at file index.
- `record update <model> <id> --data JSON|- [--if-match ETAG]`: a stale ETag exits 4.
- `record delete <model> <id> [--if-match ETAG]`: soft delete; destructive. Many: `record delete <model> [ID…] [--filter F=V]… [--search JSON]` deletes the named ids and every live record the filter matches (the ids are read first, in pages), through `batch_delete` in chunks of 100, and reports `{matched, deleted, failed, errors}`. Naming nothing is refused, never "delete all". Over `--remote`: `--search` (each record's version comes from the rows read and is sent as the batch If-Match), or several ids with `--if-match '*'` to delete them at whatever version; `--filter` is in-process only.
- `user get <id|email>`; `user create --email E [--username] [--first-name] [--last-name] [--display-name] [--password-stdin]` (through ROOT-only `UserManager.create`, whatever `REGISTRATION_MODE` says); `user set-password <user>` (the password is stdin's first line, never argv); `user disable <user>` (sets `active=false` with `update_trusted` and revokes every session); `user enable <user>`.
- `team create --name N [--description] [--parent ID]`; `team members <team>`; `team add-member <team> <user> <role>` (the same as `role grant`); `team remove-member <team> <user>` (the same as `role revoke`; destructive).
- `role list [--team ID]` (system roles when no team is given); `role grant <team> <user> <role>` (adds the membership, or changes its role; a role is named by id, else by name, the team's own first, then a system role); `role revoke <team> <user>` (soft-deletes the membership; destructive).
- `extension list`; `extension info <name>`: the manifest, plus `loaded`.
- `cache clear [--model M]…` (destructive): clears the shared Valkey entity and response caches for those models' tables, or every model's.
- `orphans` (read-only): counts, for every foreign key of the loaded models, the live records that point to a missing or soft-deleted one, with a few ids. It reads every referencing table in full.
- `migrate [up]` (upgrade core and extensions to head, then seed; `--dry-run` refused), `migrate status` (each component's heads against its current revisions), `migrate down --to TARGET` (destructive), `migrate verify <core|extension>` (read-only: how that component's live tables differ from its models, by alembic `compare_metadata` limited to the tables it owns), `migrate stamp <core|extension> [--to head]` (adopts a schema that already exists, such as tables created from models before the component had migrations: it verifies first, refuses with exit 4 and the differences, otherwise records the revision without migrating; audited), `migrate revision <extension> -m MSG [--empty]` (writes the extension's next revision into its `migrations/versions`, autogenerated from its models against this database, so for a complete 001 point it at an empty one; honours `--extensions-path` for consumer extensions).
- `seed`: inserts every model's missing seed rows (`ModelRegistry._seed`). Admin boots skip seeding.
- `api-key create --name N [--user] [--team] [--role] [--expires-at] [--limited-to agent:<id>]` (prints the raw key once), `api-key list [--user] [--include-revoked]`, `api-key revoke <id>` (destructive). These ship as the `auth_api_keys` extension's `CLI_ApiKeys.py` (`GROUP = "api-key"`).
- `<group> <command> …`: from extensions.

## Global options (before or after the command)

`--extensions CSV`, `--extensions-path PATH` (else `APP_EXTENSIONS` / `EXTENSIONS_PATH`), `--format json|table`, `--dry-run`, `--as USER`, `--reason TEXT`, `--yes`, `--remote URL`.

## Output and exit codes

stdout carries one JSON envelope: `{ok, command, dry_run, result | error, exit_code, …}`, plus `audited`, `caches_cleared` and `notes` after a real mutation, and `skipped_hooks` after a dry run. Logs go to stderr while a command runs (`lib.Logging.route_logs_to`), and move back afterwards. `--format table` prints rows or key/value lines instead.

| Code | Meaning | From |
|---|---|---|
| 0 | ok | |
| 1 | error | anything else |
| 2 | usage | bad arguments or JSON, destructive without `--yes`, an in-process-only option over `--remote` |
| 3 | not found | 404, unknown model, `--as` naming no single live user |
| 4 | conflict | 409, 412 (stale If-Match), 428 (If-Match required over REST) |
| 5 | permission | 401, 403 |
| 6 | validation | 400, 422, pydantic `ValidationError` |
| 7 | dry run refused | `--dry-run` with `--remote` |

## In-process execution

- **Boot:** `instance()` with `RUN_MIGRATIONS=false` and `SEED_DATA=false`, without uvicorn or the lifespan, so background services don't start and a read changes nothing.
- **Identity:** ROOT, or `--as <id|email>` (one live user) with that user's own permissions. Managers come from `CommandContext.manager(model)`, built for that requester, so hooks, validation, field ACLs and permission checks all run as they do for the API. Output is `manager._visible_payload` (the REST serialisation).
- **If-Match:** `--if-match` binds `lib.Preconditions.expect_versions(manager, {id: etag}, may_require=False)`. Without it the write isn't version-checked, since a direct manager call is unbound.
- **Destructive commands** run only with `--yes`, a typed `yes` at a terminal, or as a dry run.
- **Dry run** (mutating commands): `DatabaseManager.rollback_scope()` binds every sync session to one connection whose outer transaction is rolled back. A manager's `commit()` releases only a savepoint, so later reads in the command see its writes; on SQLite the scope emits `BEGIN` itself. While the scope is open, managers skip AFTER hooks (mail, uploads, webhooks don't roll back) and list them in `skipped_hooks`. The entity cache is unset for the run. A dry run writes no audit row and clears no cache. A side effect inside a manager method body itself (not a hook) still runs.
- **Audit:** with `meta_logging` loaded, every real mutation, successful or failed, writes an `AuditLog` row: `action=cli:<command>`, `user_id` = the requester, `resource_type/id` from `ctx.resource`, `additional_data {via: cli, as, reason, host, os_user, argv}`. In `argv`, each `--data` value is reduced to its keys. Every command also writes one structured log line (`cli {...}`).
- **Shared caches:** a server wires its Valkey entity and response caches in its lifespan, which the CLI doesn't run. So after a real mutation with `VALKEY_URI` set, the CLI clears both caches for every table it touched through `ctx.manager` (whole tables, since a changed index field leaves keys only the server knew).

## Remote execution (`--remote URL`)

The root key comes from `ZEPHYREX_ROOT_API_KEY` and is sent as `X-API-Key`. Requests go to `/v1/<model>` (or `--path`) with the body enveloped as `{<model>: …}` (or `--key`); a one-key response envelope is unwrapped. `list` filters only through `--search` (`POST …/search`). REST requires If-Match on update and delete unless `IF_MATCH_REQUIRED=false`. `--dry-run` (exit 7) and `--as` (exit 2) are in-process only.

## Extension commands

An extension's directory may hold `CLI_<Name>.py` defining `register(group: CommandGroup)`. Each `group.command(name, handler, help=…, mutates=…, destructive=…, remote=…)` returns an `argparse` parser for the command's own arguments. A handler is `(ctx: CommandContext, args) -> JSON-ready result`; a remote handler is `(client: RemoteClient, args)`. Commands mount as `zephyrex <group> <command>`, where the group is the module's `GROUP` (else the extension's name), only when the extension is in `--extensions`/`APP_EXTENSIONS`. A mutating handler names what it changed in `ctx.resource` and gets dry runs, audit and cache clearing from `execute`. A group named like a core command is refused.

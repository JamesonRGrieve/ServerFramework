# SPDX-License-Identifier: AGPL-3.0-or-later
import logging
import os
import secrets
import sys
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

import tldextract
from dotenv import find_dotenv, load_dotenv
from pydantic import BaseModel, field_validator, model_validator

_env_logger = logging.getLogger("zephyrex.environment")


def _import_inflect_engine() -> Any:
    """``inflect.engine``, imported without typeguard instrumentation.

    inflect 7.x decorates 22 methods with typeguard 4.x's ``@typechecked``,
    and each decoration re-reads and re-parses inflect's whole 4,000-line
    module to instrument one function: 5.5 s of CPU in every process
    (server workers, test workers, the CLI), about 90% of importing this
    module (58133, 2026-12-05). The decorator is an identity function for
    this one import only. Should anything have imported inflect first, it
    is used as it is; without typeguard, inflect is imported normally. The
    cost of either is speed, never behaviour.
    """
    if "inflect" in sys.modules:
        return sys.modules["inflect"].engine
    try:
        import typeguard
    except ImportError:
        from inflect import engine as plain_engine

        return plain_engine

    def passthrough(target: Any = None, **_: Any) -> Any:
        return target if target is not None else (lambda inner: inner)

    original = typeguard.typechecked
    setattr(typeguard, "typechecked", passthrough)
    try:
        from inflect import engine as fast_engine
    finally:
        setattr(typeguard, "typechecked", original)
    return fast_engine


engine = _import_inflect_engine()

# The project's .env: searched from the working directory upward, never from
# the installed package's directory (that found a consumer's .env only when
# its venv sat inside the project, and loaded any .env above site-packages).
# The process environment always wins over the file (override=False).
load_dotenv(find_dotenv(usecwd=True), override=False)

inflection = engine()

# Configure inflection rules for words ending in "data"
# Since "data" is already plural, words ending in "data" should remain unchanged
inflection.defnoun("metadata", "metadata")
inflection.defnoun("userdata", "userdata")
inflection.defnoun("teamdata", "teamdata")

# Also handle the specific models we know about
inflection.defnoun("user_metadata", "user_metadata")
inflection.defnoun("team_metadata", "team_metadata")

# Add a general rule for any word ending in "data"
inflection.classical(all=True)  # Use classical Latin plurals

# Nouns whose plural is the word itself on purpose (the defnoun lines above).
_INVARIANT_NOUNS = frozenset(
    {"metadata", "userdata", "teamdata", "user_metadata", "team_metadata"}
)
_modern = engine()


def plural_noun(word: str) -> str:
    """The plural a resource carries on the wire (list envelopes, GraphQL
    collections, SDK names): ``inflection``'s classical plural, unless that is
    the word itself and the word isn't a declared invariant. Classical Latin
    gives ``status`` -> ``status`` (and ``entity_status``, ``apparatus``,
    ``nexus``), so a list envelope couldn't be told from a single record's
    (a create of ``{"status": {...}}`` read as a malformed plural); those take
    the modern plural (``statuses``) instead. Every other name, ``personae``
    and ``metadata`` included, is unchanged."""
    plural = inflection.plural(word)
    if plural != word or word in _INVARIANT_NOUNS:
        return str(plural)
    return str(_modern.plural(word))


ENVIRONMENT_NAMES = frozenset({"local", "staging", "development", "production", "ci"})
DEFAULT_ENVIRONMENT = "local"
# Held to production's secrets, and served no development surfaces.
PRODUCTION_LIKE_ENVIRONMENTS = frozenset({"production", "staging"})
# Short names APP_ENV accepts for the canonical ones.
_ENVIRONMENT_ALIASES = {"prod": "production", "dev": "development"}


def canonical_environment(environment: Optional[str], app_env: Optional[str]) -> str:
    """The one environment name, from ``ENVIRONMENT`` and its legacy alias
    ``APP_ENV``. ``ENVIRONMENT`` wins unless it is unset or ``local`` (its
    default); then ``APP_ENV`` names it, short forms included (``prod``,
    ``dev``). An ``APP_ENV`` that names no environment is ignored.

    The fail-closed secrets gate (``AppSettings``) and the runtime gates
    (:func:`resolve_environment`: docs, CORS, GraphiQL, live credentials)
    both read this. They used to resolve separately, so ``APP_ENV=prod``
    enforced production secrets while serving public docs and GraphiQL
    and picking the test credentials (security audit, 2026-12-04)."""
    name = (environment or "").strip().lower() or DEFAULT_ENVIRONMENT
    if name != DEFAULT_ENVIRONMENT:
        return name
    alias = (app_env or "").strip().lower()
    alias = _ENVIRONMENT_ALIASES.get(alias, alias)
    return alias if alias in ENVIRONMENT_NAMES else DEFAULT_ENVIRONMENT


# Development secrets generated for this process: every validation of
# AppSettings (a settings refresh) reuses them, so a token signed before a
# refresh still verifies after it.
_GENERATED_DEV_SECRETS: Dict[str, str] = {}


def _generated_dev_secret(name: str) -> str:
    return _GENERATED_DEV_SECRETS.setdefault(name, secrets.token_urlsafe(32))


# Defaults extensions and providers declare in ``_env``, by variable name;
# the first declaration of a name wins.
_EXTENSION_ENV_DEFAULTS: Dict[str, str] = {}


def extension_env_defaults() -> Dict[str, str]:
    """The defaults extensions have declared (``_env``), by variable name."""
    return dict(_EXTENSION_ENV_DEFAULTS)


class AppSettings(BaseModel):
    ENVIRONMENT: Literal["local", "staging", "development", "production", "ci"] = (
        "local"
    )
    # Legacy alias. Deployments that document APP_ENV instead of ENVIRONMENT
    # set this and we forward it onto ENVIRONMENT in the model_validator below
    # so every fail-closed gate sees one source of truth.
    APP_ENV: Optional[str] = None

    APP_NAME: str = "Zephyrex"
    APP_DESCRIPTION: str = "Zephyrex Framework Server"
    APP_VERSION: str = "0.0.0"
    # Where this server's source is offered (AGPL-3.0 section 13, GET
    # /source): a deployment running modified code points it at its own.
    APP_REPOSITORY: str = (
        "https://git.zephyrex.dev/ZephyrexTechnologies/ServerFramework"
    )
    APP_EXTENSIONS: str = ""
    # Empty default: consumers choose extensions explicitly via run() or
    # instance(). The test conftest sets _CORE_TEST_EXTENSIONS for the
    # test suite. The old default "email,auth_mfa,database,meta_logging,
    # payment" is NOT restored here — consumers must opt in.

    ROOT_API_KEY: str = "n0ne"
    JWT_SECRET: str = ""
    JWT_SECRET_PREVIOUS: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_AUDIENCE: str = "zephyrex"
    JWT_ISSUER: str = "zephyrex"
    SERVER_URI: str = "http://localhost:1996"
    ALLOWED_DOMAINS: str = ""
    # Comma-separated list of trusted-proxy CIDRs/IPs from which the
    # framework will honour X-Forwarded-For. Empty = do not trust the
    # header. Set to a real proxy CIDR (e.g. "10.0.0.0/8") in production.
    TRUSTED_PROXIES: str = ""
    # Domain attribute of the zx_session / zx_csrf cookies. Empty = host-only
    # (the API's own host); set a parent domain (e.g. "example.com") when the
    # web app is served from a sibling subdomain.
    SESSION_COOKIE_DOMAIN: str = ""
    BCRYPT_ROUNDS: int = 12
    # How recently a requester must have signed in (proven a credential) to
    # take an irreversible account action: consent to a merge, issue an API
    # key, disable or delete a second factor. Older sessions get a 401
    # step_up_required (logic/BLL_Auth/recent_auth.py).
    STEP_UP_MAX_AGE_SECONDS: int = 900
    # Whether registration endpoints accept arbitrary metadata fields.
    # When false (default), unknown fields in the registration body are
    # rejected with a 422 instead of being silently stored as metadata.
    ACCEPT_REGISTRATION_METADATA: str = "false"

    DATABASE_TYPE: str = "sqlite"
    DATABASE_NAME: Optional[str] = "database"
    DATABASE_PATH: str = ""
    DATABASE_SSL: str = "require"
    DATABASE_HOST: str = "localhost"
    DATABASE_PORT: str = "5432"
    DATABASE_USER: Optional[str] = None
    DATABASE_PASSWORD: str = ""
    # A unit of work open longer than this logs a warning when it ends: on
    # SQLite it held the only write lock that long (zephyrex.database.UnitOfWork).
    DATABASE_UNIT_OF_WORK_WARN_SECONDS: float = 5.0
    # On PostgreSQL (psycopg) a session's plain reads run without BEGIN and
    # ROLLBACK; anything else begins a transaction first
    # (zephyrex.database.LazyBegin). "false" turns it off.
    DATABASE_LAZY_BEGIN: str = "true"
    # Pools hand out the most recently returned connection, so a few stay
    # warm (zephyrex.database.PoolReuse). "false" restores FIFO.
    DATABASE_POOL_LIFO: str = "true"
    # A connection kept out of its pool longer than this is logged as a
    # possible leak (zephyrex.database.PoolMonitor). "0" turns it off.
    DATABASE_POOL_LEAK_SECONDS: str = "60"
    # Report statements, and waits for a connection, that take this many
    # seconds or more (zephyrex.database.SlowQueries). "0" is off.
    DATABASE_SLOW_QUERY_SECONDS: str = "0"
    # psycopg prepares a statement after this many runs on one connection;
    # unset keeps psycopg's 5, "none" never prepares (a pooler that can't
    # hold prepared statements).
    DATABASE_PREPARE_THRESHOLD: str = ""
    # PostgreSQL JIT on the framework's connections: "off" (default), "on",
    # or "server" to keep the server's setting (zephyrex.database.PoolReuse).
    DATABASE_JIT: str = "off"

    EXTENSIONS_PATH: str = ""

    LOCALIZATION: str = "en"
    REST: str = "true"
    GQL: str = "true"
    GQL_DEPTH: int = 10
    MCP: str = "false"
    VALKEY_URI: str = ""
    # With VALKEY_URI set, cache user/team/role/permission/session rows in
    # Valkey; "false" leaves every read to the database.
    VALKEY_ENTITY_CACHE: str = "true"
    # At boot, add the reference-column (<name>_id) indexes the models declare
    # and the database lacks; "false" leaves the schema to migrations alone.
    DB_ENSURE_REFERENCE_INDEXES: str = "true"
    LOG_FORMAT: str = "%(asctime)s | %(levelname)s | %(message)s"
    LOG_LEVEL: str = "INFO"
    EXPOSE_DOCS: str = "false"
    REGISTRATION_DISABLED: str = "false"
    # open: anyone; invite: by invitation; sso: only through an external identity
    # provider (OAuth, X.509, forward auth, LDAP), never by local sign-up; closed: nobody.
    REGISTRATION_MODE: Literal["open", "invite", "sso", "closed"] = "open"
    SEED_DATA: str = "true"
    # Optimistic concurrency (zephyrex.lib.Preconditions): a save
    # (PUT/PATCH/DELETE) that names no If-Match is refused with 428; a
    # deployment whose clients do not send it yet opts out with false.
    IF_MATCH_REQUIRED: str = "true"

    ROOT_ID: str = "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF"
    SYSTEM_ID: str = "FFFFFFFF-FFFF-FFFF-AAAA-FFFFFFFFFFFF"
    TEMPLATE_ID: str = "FFFFFFFF-FFFF-FFFF-0000-FFFFFFFFFFFF"

    SUPERADMIN_ROLE_ID: str = "FFFFFFFF-0000-0000-FFFF-FFFFFFFFFFFF"
    ADMIN_ROLE_ID: str = "FFFFFFFF-0000-0000-AAAA-FFFFFFFFFFFF"
    USER_ROLE_ID: str = "FFFFFFFF-0000-0000-0000-FFFFFFFFFFFF"

    TZ: str = "UTC"
    # Unset: zephyrex.run() picks the cores this process may use
    # (zephyrex.lib.Workers); readers outside run() treat it as 1.
    UVICORN_WORKERS: Optional[str] = None
    # zephyrex.lib.LoopWatchdog: warn, with the loop thread's stack, when the
    # event loop has not answered for this many seconds (0 turns it off).
    LOOP_STALL_WARN_SECONDS: str = "2"
    LOOP_WATCHDOG_INTERVAL_SECONDS: str = "0.5"
    # zephyrex.logic.BackgroundWork: how long shutdown and dispose wait for
    # in-flight background work (non-blocking hooks, mail, timed-out cache
    # calls) before cancelling it. uvicorn's graceful-shutdown timeout must be
    # longer. A value that is not a number of seconds, 0 or more, means 10.
    BACKGROUND_DRAIN_SECONDS: str = "10"

    @field_validator("DATABASE_NAME", "DATABASE_USER", mode="before")
    @classmethod
    def set_db_defaults(cls, v, info):
        if v is None:
            return info.data.get("APP_NAME", "Server").lower()
        return v

    @field_validator("UVICORN_WORKERS", mode="before")
    @classmethod
    def set_uvicorn_workers(cls, v, info):
        if v is None:
            log_level = info.data.get("LOG_LEVEL", "DEBUG")
            return "5" if str(log_level).lower() == "debug" else "20"
        return v

    @model_validator(mode="after")
    def _reconcile_environment_alias(self):
        """Honour APP_ENV as a legacy alias for ENVIRONMENT, by the same rule
        every runtime gate reads through :func:`resolve_environment`
        (:func:`canonical_environment`), so the secrets gate and the docs,
        CORS, GraphiQL and credential gates never see different names."""
        canonical = canonical_environment(self.ENVIRONMENT, self.APP_ENV)
        if canonical != self.ENVIRONMENT:
            object.__setattr__(self, "ENVIRONMENT", canonical)
        return self

    @model_validator(mode="after")
    def _generate_dev_secrets(self):
        """Auto-generate random secrets for non-production environments.

        In local/development/ci, an empty JWT_SECRET or the ROOT_API_KEY
        default of "n0ne" would leave the framework running with trivially
        guessable credentials. Generate random values and log a warning so
        the operator notices but doesn't have to configure secrets just to
        develop.
        """
        # Canonical here too, whatever order pydantic runs the validators in:
        # an APP_ENV=prod deployment once got generated secrets this way and
        # passed the production gate with none set (2026-12-04).
        if (
            canonical_environment(self.ENVIRONMENT, self.APP_ENV)
            in PRODUCTION_LIKE_ENVIRONMENTS
        ):
            return self
        if not (self.JWT_SECRET or "").strip():
            first = "JWT_SECRET" not in _GENERATED_DEV_SECRETS
            object.__setattr__(self, "JWT_SECRET", _generated_dev_secret("JWT_SECRET"))
            if first:
                _env_logger.warning(
                    "JWT_SECRET was empty — generated a random key for %s; tokens "
                    "will not survive a restart. Set JWT_SECRET explicitly to "
                    "suppress this warning.",
                    self.ENVIRONMENT,
                )
        if (self.ROOT_API_KEY or "").strip() in ("", "n0ne"):
            # Never logged: an unknown random key leaves root API-key access
            # closed until the operator sets one.
            first = "ROOT_API_KEY" not in _GENERATED_DEV_SECRETS
            object.__setattr__(
                self, "ROOT_API_KEY", _generated_dev_secret("ROOT_API_KEY")
            )
            if first:
                _env_logger.warning(
                    "ROOT_API_KEY was unset or default 'n0ne' — generated an "
                    "unlogged random key, so root API-key access is disabled. "
                    "Set ROOT_API_KEY to use it."
                )
        return self

    @model_validator(mode="after")
    def _enforce_production_fail_closed(self):
        """In ENVIRONMENT=production/staging, refuse insecure defaults.

        Short-circuits application start-up rather than relying on runtime
        checks scattered through the auth path. C-3: JWT_SECRET strength is
        enforced here under production; outside production we allow empty
        for test/dev convenience, since the conftest does not set one.

        The list of required secrets includes ``FRAMEWORK_FERNET_KEY``
        whenever an extension that depends on encrypted-at-rest secrets
        (e.g. ``auth_mfa``) is loaded; the
        check is in :meth:`EXT_*.validate_config` for each, but we also
        enforce here so a misconfigured production deployment cannot
        boot a partially-initialised framework.
        """
        if self.ENVIRONMENT not in PRODUCTION_LIKE_ENVIRONMENTS:
            return self
        problems: List[str] = []
        if (self.ROOT_API_KEY or "").strip() in ("", "n0ne"):
            problems.append("ROOT_API_KEY is unset or left at the default 'n0ne'")
        secret = (self.JWT_SECRET or "").strip()
        if not secret:
            problems.append("JWT_SECRET is empty")
        elif len(secret) < 32:
            problems.append(
                f"JWT_SECRET must be at least 32 characters (got {len(secret)})"
            )
        allowed = (self.ALLOWED_DOMAINS or "").strip()
        if allowed in ("", "*"):
            problems.append(
                "ALLOWED_DOMAINS must be set to explicit origins in production "
                "(got %r)" % allowed
            )
        if (self.DATABASE_PASSWORD or "").strip() in ("", "Password1!"):
            problems.append("DATABASE_PASSWORD is unset")
        # Encryption-at-rest extensions need FRAMEWORK_FERNET_KEY. Sniff
        # APP_EXTENSIONS for them; if any are loaded, the key is mandatory.
        loaded_extensions = {
            e.strip() for e in (self.APP_EXTENSIONS or "").split(",") if e.strip()
        }
        # Auto-detect which loaded extensions depend on encryption-at-rest by
        # statically scanning their package source for ``SecretEncryption``
        # imports. Maintaining a hardcoded list here is a footgun: a new
        # extension that adopts ``encrypt_secret`` would silently boot in
        # production without a Fernet key. The static scan is conservative —
        # any ``import`` reference to ``SecretEncryption`` flags the
        # extension as dependent.
        encryption_dependent = _discover_encryption_dependent(loaded_extensions)
        # The core encrypts secrets too (a provider instance's write-only
        # settings), whatever extensions are loaded: without the key such a
        # deployment started and then failed its first secret write.
        core_encryption = _discover_core_encryption_users()
        # These checks run while this module is first imported (the module-level
        # ``settings``), before ``env()`` below is defined: read os.environ directly.
        if encryption_dependent or core_encryption:
            fernet_key = (os.environ.get("FRAMEWORK_FERNET_KEY") or "").strip()
            if not fernet_key and encryption_dependent:
                problems.append(
                    "FRAMEWORK_FERNET_KEY is unset but the loaded extensions "
                    f"include {sorted(encryption_dependent)} "
                    "which require encryption-at-rest"
                )
            elif not fernet_key:
                problems.append(
                    "FRAMEWORK_FERNET_KEY is unset but the framework core "
                    f"encrypts secrets at rest ({', '.join(sorted(core_encryption))})"
                )
        # PostgreSQL ``sslmode=disable`` is unsafe in production: traffic
        # to the DB cluster is unencrypted and unauthenticated. The
        # default of "require" enforces TLS without certificate
        # validation; "verify-full" is the strict posture that also
        # validates the cert chain. Operators with a private VPC where
        # TLS terminates at a sidecar can opt out via
        # ``ALLOW_PLAINTEXT_DATABASE=true``.
        ssl_mode = (self.DATABASE_SSL or "").strip().lower()
        if ssl_mode in ("", "disable", "allow", "prefer"):
            if (os.environ.get("ALLOW_PLAINTEXT_DATABASE") or "").lower() != "true":
                problems.append(
                    f"DATABASE_SSL={ssl_mode!r} is unsafe in production "
                    "(use 'require' or 'verify-full', or set "
                    "ALLOW_PLAINTEXT_DATABASE=true to acknowledge)"
                )
        # H-5 — DISABLE_SSRF_GUARD turns ProviderHTTPClient into an open
        # egress oracle. It exists for unit tests; production/staging
        # must reject it loudly rather than silently boot with the guard
        # off because of one stray env variable in the deploy.
        ssrf_disable = (os.environ.get("DISABLE_SSRF_GUARD") or "").strip().lower()
        if ssrf_disable in ("1", "true", "yes", "on"):
            problems.append(
                "DISABLE_SSRF_GUARD is truthy; outbound SSRF protection "
                "must remain enabled in production/staging"
            )
        if problems:
            raise ValueError(
                "Insecure production configuration: " + "; ".join(problems)
            )
        return self

    model_config = {"env_file": ".env", "case_sensitive": True, "extra": "ignore"}  # type: ignore[typeddict-unknown-key]

    @classmethod
    def register_env_vars(cls, env: Optional[Dict[str, Any]]) -> None:
        """Record the defaults an extension or provider declares (``_env``).

        A name that is a settings field is skipped: its value comes from the
        environment or the field's own default, never from whichever
        extension declared it last (the database providers each declared a
        different DATABASE_PORT)."""
        for var_name, default_value in (env or {}).items():
            if var_name in cls.model_fields:
                continue
            _EXTENSION_ENV_DEFAULTS.setdefault(var_name, str(default_value))


# The framework's own modules that hold the encryption helper or the settings
# that check for it: they name it without encrypting anything.
_ENCRYPTION_HOMES = frozenset({"lib/SecretEncryption.py", "lib/Environment.py"})


def _discover_core_encryption_users() -> set:
    """The core modules (outside ``extensions/``, tests and the testing
    package) whose source references ``SecretEncryption``, as paths
    relative to the package: by the same static scan as
    :func:`_discover_encryption_dependent`. Empty on an unreadable tree."""
    import pathlib

    try:
        root = pathlib.Path(__file__).parent.parent
        sources = list(root.rglob("*.py"))
    except OSError:
        return set()
    users: set = set()
    for src in sources:
        relative = src.relative_to(root).as_posix()
        if (
            relative.split("/", 1)[0] in ("extensions", "testing")
            or src.name.endswith("_test.py")
            or relative in _ENCRYPTION_HOMES
        ):
            continue
        try:
            text = src.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "SecretEncryption" in text:
            users.add(relative)
    return users


def _discover_encryption_dependent(extension_names: set) -> set:
    """Return the subset of ``extension_names`` whose package source
    references the ``SecretEncryption`` helper.

    Static scan of ``src/zephyrex/extensions/<name>/*.py`` for
    ``SecretEncryption`` imports. Conservative: any reference flags the
    extension as dependent. Falls back to an empty set on I/O errors so
    a discovery failure cannot crash the startup path; the caller treats
    a missing entry as "no encryption needed" which is the safe default
    when the source tree is unreadable.
    """
    import pathlib

    if not extension_names:
        return set()
    try:
        ext_dir = pathlib.Path(__file__).parent.parent / "extensions"
    except Exception:
        return set()
    if not ext_dir.is_dir():
        return set()
    dependent: set = set()
    for name in extension_names:
        pkg = ext_dir / name
        if not pkg.is_dir():
            continue
        try:
            for src in pkg.rglob("*.py"):
                if src.name.endswith("_test.py"):
                    continue
                try:
                    text = src.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "SecretEncryption" in text:
                    dependent.add(name)
                    break
        except OSError:
            continue
    return dependent


settings = AppSettings.model_validate(os.environ)


def _edit_distance(a: str, b: str) -> int:
    """Levenshtein distance between two strings."""
    if len(a) < len(b):
        return _edit_distance(b, a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(
                min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (0 if ca == cb else 1))
            )
        prev = curr
    return prev[-1]


_NEAR_MISS_DISTANCE = 2


def _within_edit_distance(a: str, b: str, limit: int = _NEAR_MISS_DISTANCE) -> bool:
    """Whether ``a`` and ``b`` are at most ``limit`` edits apart.

    Only the diagonal band ``|i - j| <= limit`` can stay within the limit,
    and the answer is no as soon as a whole row exceeds it, so a pair costs
    O(len * limit) at most and usually a row or two."""
    if abs(len(a) - len(b)) > limit:
        return False
    big = limit + 1
    prev = [j if j <= limit else big for j in range(len(b) + 1)]
    for i in range(1, len(a) + 1):
        lo, hi = max(1, i - limit), min(len(b), i + limit)
        curr = [big] * (len(b) + 1)
        if i <= limit:
            curr[0] = i
        ca = a[i - 1]
        for j in range(lo, hi + 1):
            cost = prev[j - 1] + (ca != b[j - 1])
            if prev[j] + 1 < cost:
                cost = prev[j] + 1
            if curr[j - 1] + 1 < cost:
                cost = curr[j - 1] + 1
            curr[j] = cost if cost < big else big
        if min(curr[max(0, lo - 1) : hi + 1]) > limit:
            return False
        prev = curr
    return prev[len(b)] <= limit


def _warn_near_miss_env_vars() -> None:
    """Log warnings for env vars that look like typos of known fields.

    Runs in every process at import, over the whole environment: fields are
    bucketed by length and compared with a bounded distance, so the cost
    stays small however large the environment is."""
    known = set(AppSettings.model_fields)
    by_length: Dict[int, List[str]] = {}
    for field_name in sorted(known):
        by_length.setdefault(len(field_name), []).append(field_name)
    for var in os.environ:
        if var in known or var.startswith("_"):
            continue
        for length in range(
            len(var) - _NEAR_MISS_DISTANCE, len(var) + _NEAR_MISS_DISTANCE + 1
        ):
            match = next(
                (f for f in by_length.get(length, ()) if _within_edit_distance(var, f)),
                None,
            )
            if match is not None:
                _env_logger.warning(
                    "Unrecognized env var %r is similar to %r — possible typo?",
                    var,
                    match,
                )
                break


_warn_near_miss_env_vars()


def refresh_settings() -> None:
    """Re-read os.environ into the cached settings singleton.

    Test-only — production code should never need this.
    """
    global settings
    settings = AppSettings.model_validate(os.environ)


def register_extension_env_vars(env: Optional[Dict[str, Any]]) -> None:
    """Record the defaults an extension or provider declares (``_env``).

    The settings singleton is left as it is. Every registration used to
    re-validate it: in development that generated new secrets (so tokens
    signed earlier no longer verified), in production it re-scanned the
    extensions' source, and every field an extension also declared took
    the last declaration's default."""
    AppSettings.register_env_vars(env)


def resolve_environment() -> str:
    """Canonical environment name (:func:`canonical_environment`) from
    ``ENVIRONMENT`` and ``APP_ENV``, lowercase.

    Reads ``os.environ`` directly so monkeypatching is honoured.
    """
    return canonical_environment(
        os.environ.get("ENVIRONMENT"), os.environ.get("APP_ENV")
    )


def is_production() -> bool:
    return resolve_environment() == "production"


def is_staging() -> bool:
    return resolve_environment() == "staging"


def is_production_like() -> bool:
    """Production or staging: the environments ``AppSettings`` holds to
    production's secrets, and that must not serve development surfaces
    (public OpenAPI docs, a wildcard CORS fallback)."""
    return resolve_environment() in PRODUCTION_LIKE_ENVIRONMENTS


DEVELOPMENT_ENVIRONMENTS = frozenset({"development", "dev", "local", "ci", "test"})


def graphql_developer_tools() -> bool:
    """Whether GraphQL serves its browser IDE (GraphiQL) and answers
    schema introspection: in development environments only, unless
    ``GRAPHQL_DEV_TOOLS`` says otherwise ("true"/"false"). A production app
    served GraphiQL publicly because the framework left Strawberry's
    defaults on (security audit, 2026-12-04)."""
    raw = (os.environ.get("GRAPHQL_DEV_TOOLS") or "").strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    return resolve_environment() in DEVELOPMENT_ENVIRONMENTS


def graphql_router_options() -> dict:
    """The ``GraphQLRouter`` options every framework GraphQL mount uses:
    GraphiQL only where :func:`graphql_developer_tools` allows it."""
    return {"graphql_ide": "graphiql" if graphql_developer_tools() else None}


def env(var: str, default: Optional[str] = "") -> str:
    """The value of ``var``.

    A settings field answers from the settings. Any other name answers, in
    order: the process environment (an empty value counts as set), the
    caller's ``default`` when one is given, the default an extension or
    provider declared for it in ``_env``, then ``""``.
    """
    if hasattr(settings, var):
        value = getattr(settings, var)
        return str(value) if value is not None else (default or "")
    value = os.environ.get(var)
    if value is not None:
        return value
    if default:
        return default
    return _EXTENSION_ENV_DEFAULTS.get(var, "")


def env_is_set(var: str) -> bool:
    """Whether the deployment configured ``var``: a settings field with a
    non-empty value, or a non-empty process environment variable.

    Unlike :func:`env`, a default an extension or provider declared in
    ``_env`` does not count. Use this, not ``bool(env(name))``, wherever
    the question is "did the operator configure it" (readiness, which
    providers to seed, what a status report calls set): declared defaults
    answer ``env()`` for every provider, configured or not.
    """
    if hasattr(settings, var):
        value = getattr(settings, var)
        return value is not None and bool(str(value).strip())
    return bool(os.environ.get(var, "").strip())


def env_bool(var: str, default: bool = False) -> bool:
    """Get an environment variable as a boolean.

    Truthy values: ``"true"``, ``"1"``, ``"yes"``, ``"on"`` (case-insensitive).
    Everything else (including empty/absent) is falsy.
    """
    val = env(var, "").strip().lower()
    if not val:
        return default
    return val in ("true", "1", "yes", "on")


def env_int(var: str, default: int = 0) -> int:
    """Get an environment variable as an integer, with a fallback default."""
    val = env(var, "").strip()
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


# The public suffix list bundled with tldextract, read offline. Its default
# extractor fetches the live list from the internet on first use (an
# unchecked outbound request that blocks) and caches it under $HOME.
_TLD_EXTRACT = tldextract.TLDExtract(cache_dir=None, suffix_list_urls=())


def extract_base_domain(uri: str) -> str:
    """
    Extracts the base domain or IP address from a given URI or email-like string.

    This function handles a wide range of inputs including:
    - Fully qualified domain names with subdomains
    - IPv4 and IPv6 addresses (with optional ports)
    - 'localhost' (with optional ports)
    - Email addresses (e.g., 'user@example.com')
    - Malformed or partial URIs

    It uses standard library `urllib.parse` for parsing and `tldextract` to properly
    identify base domains including multi-part TLDs (e.g., '.co.uk', '.gov.in').

    Special handling ensures that IPv6 addresses are preserved with brackets,
    as per RFC 3986.

    Args:
        uri (str): A URI string, potentially including protocol, domain/IP, port,
                path, query parameters, or even an email address.

    Returns:
        str: The base domain (e.g., 'example.com'), IP address (e.g., '10.0.0.1'),
            or bracketed IPv6 (e.g., '[::1]') suitable for use in email generation,
            logging, or domain-based access controls.
    """
    if not uri:
        return ""

    # Handle accidental email input (e.g., root@example.com)
    if "@" in uri and "://" not in uri:
        uri = "http://" + uri.split("@")[-1]

    parsed = urlparse(uri)
    hostname = parsed.hostname
    netloc = parsed.netloc

    if not hostname:
        return ""

    # Detect IPv6 by presence of colon but not in domain (e.g., ::1, fe80::)
    if ":" in hostname and not hostname.count("."):
        # Strip port if present: [::1]:8080 → [::1]
        if netloc.startswith("[") and "]" in netloc:
            return netloc.split("]")[0] + "]"
        return f"[{hostname}]"

    # IPv4 or localhost
    if hostname == "localhost" or all(part.isdigit() for part in hostname.split(".")):
        return hostname

    # Domain — use tldextract for .co.uk etc.
    extracted = _TLD_EXTRACT(hostname)
    if not extracted.domain and not extracted.suffix:
        return hostname  # fallback

    return ".".join(part for part in [extracted.domain, extracted.suffix] if part)

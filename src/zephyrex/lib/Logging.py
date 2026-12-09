# SPDX-License-Identifier: AGPL-3.0-or-later
"""Structured application logging contract (Item 85).

This module is the single entry point for application-level logging. It
configures `loguru` with a redaction patcher (so sensitive keys never
escape into stdout, JSON sinks, or downstream aggregators), injects a
per-request correlation id into every record, and exposes a pluggable
:class:`ErrorReporter` ABC so deployments can wire Sentry, Rollbar, or a
custom error pipeline without the framework taking a hard dependency.

Log-level taxonomy
------------------
The framework commits to a fixed taxonomy. Service authors must pick the
level that matches the *operational* meaning of the event, not the
loudness of the message:

* ``DEBUG`` — developer-only diagnostics. Off by default in production.
  Examples: query plans, intermediate values inside a hot loop, "entered
  function X with args Y".
* ``INFO`` — operational milestones. The system is healthy; this line
  records that something normal happened. Examples: "worker started",
  "request handled", "scheduled job ran".
* ``WARNING`` — degraded behavior. The request or job continues, but an
  operator monitoring dashboards should see this. Examples: retry
  succeeded after a 5xx, fallback path engaged, deprecated header used.
* ``ERROR`` — handler-level failure. A request, job, or callback failed;
  the process continues but the user-visible action did not complete.
  An on-call operator should be able to find this in the structured-log
  stream and correlate via :func:`get_correlation_id`.
* ``CRITICAL`` — process-level failure. Reserved for the framework's own
  startup-validation failures and unrecoverable conditions where the
  process should not continue serving traffic.

Correlation id propagation
--------------------------
Every log record receives ``record["extra"]["correlation_id"]``
populated from :func:`lib.RequestContext.get_correlation_id`. Inbound
middleware sets the value at ingress (derived from the W3C
``traceparent`` header when present, otherwise minted as
``uuid4().hex``). Background workers, ``asyncio.to_thread`` callbacks,
and ``asyncio.create_task`` coroutines should be wrapped via
:func:`lib.RequestContext.wrap_in_context` so the id propagates across
boundary handoffs.

Pluggable error reporting
-------------------------
:class:`ErrorReporter` is an ABC. Core ships :class:`NoopErrorReporter`
(the default) here; the concrete :class:`SentryErrorReporter` /
:class:`RollbarErrorReporter` adapters live in the ``observability``
extension — out of core so the framework wheel never carries their
optional SDKs — which wires one from ``SENTRY_DSN`` / ``ROLLBAR_TOKEN``
at on_initialize. Use
:func:`set_error_reporter` to install a different reporter at startup,
and call :func:`get_error_reporter` from exception handlers to route
uncaught exceptions to the configured backend.
"""

import logging
import re
import sys
from abc import ABC, abstractmethod
from typing import Any, Dict, Mapping, TextIO
from zoneinfo import ZoneInfo

from loguru import logger as _loguru_logger

from zephyrex.lib.Environment import env

_loguru_logger.remove()

log_level = env("LOG_LEVEL")
server_timezone = env("TZ")

# Names of `extra` keys (and headers) whose values must never appear in logs.
# Match is case-insensitive and applied recursively through nested dicts/lists.
_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "current_password",
        "new_password",
        "old_password",
        "token",
        "jwt",
        "api_key",
        "apikey",
        "x-api-key",
        "secret",
        "client_secret",
        "refresh_token",
        "access_token",
        "id_token",
        "authorization",
        "auth",
        "session_key",
        "totp_secret",
        "private_key",
    }
)

_REDACTED = "[REDACTED]"

# Regex patterns for inline-secret scrubbing in message strings.
# Format: (compiled pattern, replacement). Each pattern captures the secret
# in group 'v' and rewrites it to [REDACTED].
_INLINE_PATTERNS = [
    re.compile(
        r"(?i)\b(" + "|".join(re.escape(k) for k in _SENSITIVE_KEYS) + r")"
        r"\s*[=:]\s*['\"]?(?P<v>[^\s'\"&,;}]+)['\"]?"
    ),
    re.compile(r"(?i)Bearer\s+(?P<v>[A-Za-z0-9._\-+/=]+)"),
    re.compile(r"(?i)Basic\s+(?P<v>[A-Za-z0-9+/=]+)"),
    # A URL's userinfo password, as in postgresql://user:PASSWORD@host/db.
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s/:@'\"]*:(?P<v>[^\s/@'\"]+)@"),
]


def _scrub_value(value):
    """Recursively redact sensitive entries in dict/list/str structures."""
    if isinstance(value, dict):
        return {
            k: (_REDACTED if k.lower() in _SENSITIVE_KEYS else _scrub_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(v) for v in value)
    if isinstance(value, str):
        return _scrub_string(value)
    return value


def _redact_match(match: "re.Match[str]") -> str:
    """The match with only its secret group replaced, so a user name that
    happens to equal the password stays readable."""
    whole, start = match.group(0), match.start()
    return (
        whole[: match.start("v") - start] + _REDACTED + whole[match.end("v") - start :]
    )


def _scrub_string(text):
    """Apply inline-secret regex scrubbing to a message string."""
    if not text:
        return text
    for pattern in _INLINE_PATTERNS:
        text = pattern.sub(_redact_match, text)
    return text


def scrub_text(text: Any) -> Any:
    """``text`` with every inline secret (``token=…``, ``Bearer …``, a URL's
    password) replaced by ``[REDACTED]``; anything not a string unchanged.
    The one scrub for text that leaves the process outside the framework
    logger: uvicorn's access log, Sentry events."""
    return _scrub_string(text) if isinstance(text, str) else text


def scrub_query(query: Any) -> Any:
    """A query string, a mapping or a list of ``(key, value)`` pairs with the
    values of sensitive keys (``_SENSITIVE_KEYS``: ``token`` and the like)
    redacted, keeping its shape."""
    if isinstance(query, str):
        return _scrub_string(query)
    if isinstance(query, (list, tuple)):
        return [
            (
                [pair[0], _REDACTED]
                if isinstance(pair, (list, tuple))
                and len(pair) == 2
                and str(pair[0]).lower() in _SENSITIVE_KEYS
                else pair
            )
            for pair in query
        ]
    return _scrub_value(query)


class _AccessLogScrubber(logging.Filter):
    """Scrubs a uvicorn access record's arguments (its request line carries
    the query string) in place, keeping their shape for uvicorn's
    AccessFormatter, which unpacks them."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(scrub_text(arg) for arg in record.args)
        record.msg = scrub_text(record.msg)
        return True


def scrub_access_log() -> None:
    """Install the scrubber on ``uvicorn.access`` (idempotent). A logger's
    filters survive uvicorn's own logging dictConfig, which only replaces
    handlers and levels."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogScrubber) for f in access.filters):
        access.addFilter(_AccessLogScrubber())


scrub_access_log()


def _redaction_patcher(record):
    """Loguru patcher: scrub sensitive keys/values and inject the
    per-request ``correlation_id`` before any sink sees the record.
    """
    extras = record.get("extra")
    if extras is None:
        extras = {}
        record["extra"] = extras
    for key in list(extras.keys()):
        if key.lower() in _SENSITIVE_KEYS:
            extras[key] = _REDACTED
        else:
            extras[key] = _scrub_value(extras[key])
    # Item 85 — every log line carries the current correlation id when one
    # is set. Imported lazily to avoid a circular import (RequestContext
    # is a leaf module, but importing it eagerly at module-load time
    # could surface ordering issues during bootstrap).
    try:
        from zephyrex.lib.RequestContext import get_correlation_id

        cid = get_correlation_id()
        if cid is not None and "correlation_id" not in extras:
            extras["correlation_id"] = cid
    except ImportError:
        pass
    # Scrub the rendered message too — catches f-strings like
    # f"login attempt with password={canary}".
    record["message"] = _scrub_string(record.get("message", ""))


# Level name -> number, filled as levels are first used (custom ones too).
_LEVEL_NUMBERS: Dict[str, int] = {
    "TRACE": 5,
    "DEBUG": 10,
    "INFO": 20,
    "SUCCESS": 25,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}


class StdlibCompatibleLogger:
    """The framework logger: loguru, plus the stdlib calling conventions the
    Python standard prescribes.

    Loguru formats with ``str.format``, so ``logger.info("user %s", uid)``
    printed a literal ``%s`` and dropped ``uid``, and it files an
    ``exc_info=True`` keyword under ``extra`` instead of attaching the
    traceback. Here ``%``-style arguments are rendered and ``exc_info``
    attaches the exception; ``{}``-style calls, keyword extras, and every
    other loguru method behave exactly as in loguru. Records keep the
    caller's location (``opt(depth=...)`` skips this wrapper).
    """

    # Frames between the caller and loguru's log(): _emit and the level method.
    _WRAPPER_DEPTH = 2

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def _enabled(self, level: Any) -> bool:
        """Whether any handler takes ``level``: below loguru's lowest handler
        level the record is dropped anyway, so nothing is formatted (a
        ``logger.debug("…%s", row)`` at INFO cost a full ``%`` render and an
        ``opt()`` per call on the hot paths)."""
        core = getattr(self._inner, "_core", None)
        if core is None:
            return True
        number = level if isinstance(level, int) else _LEVEL_NUMBERS.get(level)
        if number is None:
            try:
                number = _LEVEL_NUMBERS[level] = self._inner.level(level).no
            except (TypeError, ValueError):
                return True  # loguru reports an unknown level itself
        return bool(number >= core.min_level)

    def _emit(self, level: Any, message: Any, args: tuple, kwargs: dict) -> None:
        if not self._enabled(level):
            return
        exc_info = kwargs.pop("exc_info", None)
        target = self._inner.opt(depth=self._WRAPPER_DEPTH, exception=exc_info or None)
        if args and isinstance(message, str) and "%" in message:
            try:
                message, args = message % args, ()
            except (TypeError, ValueError):
                # A "{}"-style message that merely contains a "%"; let
                # loguru format it.
                pass
        target.log(level, message, *args, **kwargs)

    def log(self, level: Any, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit(level, message, args, kwargs)

    def trace(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("TRACE", message, args, kwargs)

    def debug(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("DEBUG", message, args, kwargs)

    def info(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("INFO", message, args, kwargs)

    def success(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("SUCCESS", message, args, kwargs)

    def warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("WARNING", message, args, kwargs)

    def error(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("ERROR", message, args, kwargs)

    def critical(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("CRITICAL", message, args, kwargs)

    def exception(self, message: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("exc_info", True)
        self._emit("ERROR", message, args, kwargs)

    def bind(self, **kwargs: Any) -> "StdlibCompatibleLogger":
        return StdlibCompatibleLogger(self._inner.bind(**kwargs))

    def patch(self, patcher: Any) -> "StdlibCompatibleLogger":
        return StdlibCompatibleLogger(self._inner.patch(patcher))

    def __getattr__(self, name: str) -> Any:
        # add/remove/level/opt/contextualize/... are loguru's own.
        return getattr(self._inner, name)


logger = StdlibCompatibleLogger(_loguru_logger.patch(_redaction_patcher))


def format_with_timezone(record):
    """Format log record with server timezone"""
    if server_timezone != "UTC":
        # Convert UTC time to server timezone for display
        utc_time = record["time"].replace(tzinfo=ZoneInfo("UTC"))
        local_time = utc_time.astimezone(ZoneInfo(server_timezone))
        record["time"] = local_time
    return record


LOG_LEVEL_MAP = {
    "CRITICAL": 50,
    "ERROR": 40,
    "WARNING": 30,
    "INFO": 20,
    "DEBUG": 10,
    "VERBOSE": 5,
    "SQL": 3,
    "NOTSET": 0,
}
logger.level("VERBOSE", no=5, color="<blue>")
logger.level("SQL", no=3, color="<magenta>")

_log_format_setting = env("LOG_FORMAT")


def _add_log_sink(stream: TextIO) -> int:
    """Add the framework's log sink on ``stream`` (JSON lines when
    ``LOG_FORMAT=json``). diagnose=False: a traceback never prints its frames'
    local variables, which hold passwords, hashes and tokens."""
    return int(
        logger.add(
            stream,
            level=log_level,
            filter=format_with_timezone,
            serialize=_log_format_setting.lower() == "json",
            diagnose=False,
        )
    )


_log_stream: TextIO = sys.stdout
_log_sink_id = _add_log_sink(_log_stream)


def route_logs_to(stream: TextIO) -> TextIO:
    """Move the framework's log sink to ``stream`` and return the stream it
    left. The admin CLI sends logs to stderr so stdout carries only its JSON
    result, and moves them back when the command ends."""
    global _log_sink_id, _log_stream
    previous = _log_stream
    logger.remove(_log_sink_id)
    _log_stream = stream
    _log_sink_id = _add_log_sink(stream)
    return previous


# ---------------------------------------------------------------------------
# Item 85 — Pluggable error reporter
# ---------------------------------------------------------------------------


class ErrorReporter(ABC):
    """Pluggable error-reporting sink.

    Concrete subclasses route exceptions to a backend (Sentry, Rollbar,
    in-house pipeline) without the framework taking a hard dependency on
    that backend. The default install is :class:`NoopErrorReporter`;
    deployments override at startup via :func:`set_error_reporter`.

    The framework's exception handlers always call
    ``get_error_reporter().report(exc, {"path": ..., "method": ...})``;
    the helper attaches ``correlation_id``, ``request_user``, and
    ``traceparent`` from the active request context automatically before
    delegating to the subclass.
    """

    @abstractmethod
    def report(self, exception: BaseException, context: Mapping[str, Any]) -> None:
        """Send ``exception`` (with its traceback) to the underlying
        reporting backend. ``context`` is a free-form mapping of extra
        fields the caller wants attached (e.g. request path, user id).
        Implementations must never raise — they should swallow backend
        errors so the framework's exception path is not derailed by a
        misconfigured reporter."""


class NoopErrorReporter(ErrorReporter):
    """Default reporter — silently drops every report. Used in tests
    and in deployments that have not configured an external backend."""

    def report(self, exception: BaseException, context: Mapping[str, Any]) -> None:
        return None


_active_reporter: ErrorReporter = NoopErrorReporter()


def set_error_reporter(reporter: ErrorReporter) -> None:
    """Install ``reporter`` as the framework-wide error sink. Called once
    at startup from deployment-specific bootstrap code."""
    global _active_reporter
    if not isinstance(reporter, ErrorReporter):
        raise TypeError(
            "set_error_reporter requires an ErrorReporter subclass; "
            f"got {type(reporter).__name__}"
        )
    _active_reporter = reporter


def get_error_reporter() -> ErrorReporter:
    """Return the active reporter, attaching request-scoped fields
    (``correlation_id``, ``request_user``, ``traceparent``) on every
    :meth:`ErrorReporter.report` call so callers do not have to remember
    to forward them. Returns a thin wrapper around the configured
    reporter rather than the reporter itself."""
    return _ContextEnrichingReporter(_active_reporter)


def installed_error_reporter() -> ErrorReporter:
    """The reporter ``set_error_reporter`` installed, unwrapped: to tell which
    sink is configured. Report through :func:`get_error_reporter`."""
    return _active_reporter


class _ContextEnrichingReporter(ErrorReporter):
    """Decorator around an :class:`ErrorReporter` that, on every
    :meth:`report` call, copies the current ``correlation_id``,
    ``request_user``, and ``traceparent`` into the caller's context
    mapping before delegating. Exposed only via
    :func:`get_error_reporter` — deployments that want raw access to
    their concrete reporter should keep their own reference."""

    def __init__(self, inner: ErrorReporter) -> None:
        self._inner = inner

    def report(self, exception: BaseException, context: Mapping[str, Any]) -> None:
        enriched: dict[str, Any] = dict(context) if context else {}
        try:
            from zephyrex.lib.RequestContext import get_correlation_id, get_request_user

            cid = get_correlation_id()
            if cid is not None and "correlation_id" not in enriched:
                enriched["correlation_id"] = cid
            user = get_request_user()
            if user is not None and "request_user" not in enriched:
                enriched["request_user"] = user
        except ImportError:
            pass
        try:
            from zephyrex.lib.ProviderHTTPClient import get_traceparent

            tp = get_traceparent()
            if tp is not None and "traceparent" not in enriched:
                enriched["traceparent"] = tp
        except ImportError:
            pass
        return self._inner.report(exception, enriched)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Security tests for the logging subsystem.

These tests assert that the framework's logger redacts known-sensitive
keyword arguments and structured-log fields. A sloppy extension author who
calls ``logger.info("user logged in", password=password)`` should not leak
the password to stdout — the framework must scrub it.

Most of these tests are EXPECTED FAIL today: ``src/lib/Logging.py`` does
not install any redaction filter (see file contents — only a single
``logger.add(sys.stdout, level=log_level, filter=format_with_timezone)``).
Surfacing these failures is the audit's intent.
"""

from __future__ import annotations

import io
import sys

import pytest
from loguru import logger as loguru_logger

from zephyrex.lib.Logging import logger

SENSITIVE_KEYS = (
    "password",
    "current_password",
    "new_password",
    "token",
    "jwt",
    "api_key",
    "secret",
    "client_secret",
    "refresh_token",
    "authorization",
)


@pytest.fixture
def captured_log_output():
    """Attach a temporary loguru sink to capture log records, then detach.

    Yields the StringIO buffer; tests read ``buffer.getvalue()``.
    """
    buffer = io.StringIO()
    sink_id = loguru_logger.add(buffer, level="DEBUG", format="{message} | {extra}")
    try:
        yield buffer
    finally:
        loguru_logger.remove(sink_id)


@pytest.mark.security
@pytest.mark.parametrize("key", SENSITIVE_KEYS)
def test_log_redacts_sensitive_kwarg(captured_log_output, key):
    """``logger.info(..., <sensitive>=<value>)`` must NOT contain the value.

    EXPECTED FAIL today — no redaction filter is installed in lib/Logging.py.
    Surfaces the gap.
    """
    canary = "CANARY-VALUE-THAT-MUST-NEVER-APPEAR-IN-LOGS"
    # Bind the sensitive kwarg via loguru's structured-extra mechanism.
    logger.bind(**{key: canary}).info(f"event with sensitive {key}")

    output = captured_log_output.getvalue()
    assert canary not in output, (
        f"Logger leaked sensitive value bound to '{key}': "
        f"value {canary!r} appeared in log output. "
        "lib/Logging.py needs a redaction filter for sensitive kwargs."
    )


@pytest.mark.security
def test_log_redacts_authorization_header_in_request_dump(captured_log_output):
    """A request object's Authorization header must not appear in logs."""
    bearer = "Bearer secret-token-CANARY-12345"
    logger.bind(headers={"Authorization": bearer}).info("incoming request")

    output = captured_log_output.getvalue()
    assert "secret-token-CANARY-12345" not in output, (
        "Authorization-header value leaked into logs. "
        "lib/Logging.py needs a request-header sanitizer."
    )


@pytest.mark.security
def test_log_redacts_password_in_message_string(captured_log_output):
    """A password embedded in the log message body must be scrubbed.

    Catches the case where a developer interpolates a password directly
    into the log string instead of passing it as a kwarg.
    """
    canary = "literal-password-CANARY-67890"
    logger.info(f"login attempt with password={canary}")

    output = captured_log_output.getvalue()
    assert canary not in output, (
        "Logger emitted a literal password embedded in message text. "
        "lib/Logging.py needs a regex-based scrubber for inline secrets."
    )


@pytest.fixture
def captured_records():
    """Collect loguru records (message, function, exception) from a sink."""
    records = []
    sink_id = loguru_logger.add(
        lambda message: records.append(message.record), level="DEBUG"
    )
    try:
        yield records
    finally:
        loguru_logger.remove(sink_id)


class TestStdlibCallingConventions:
    """Loguru alone printed "%s" literally and dropped the argument (122 call
    sites), and filed exc_info under extra instead of attaching the
    traceback (22 call sites)."""

    def test_percent_style_arguments_are_rendered(self, captured_records):
        logger.warning("user %s failed %d times (%d%%)", "alice", 3, 50)
        assert captured_records[-1]["message"] == "user alice failed 3 times (50%)"

    def test_brace_style_arguments_still_work(self, captured_records):
        logger.info("user {} failed {} times", "alice", 3)
        assert captured_records[-1]["message"] == "user alice failed 3 times"

    def test_percent_formatted_message_keeps_literal_braces(self, captured_records):
        logger.info("payload {raw} for %s", "alice")
        assert captured_records[-1]["message"] == "payload {raw} for alice"

    def test_exc_info_attaches_the_traceback(self, captured_records):
        try:
            raise ValueError("boom")
        except ValueError:
            logger.error("failed: %s", "op", exc_info=True)
        exception = captured_records[-1]["exception"]
        assert exception is not None and exception.type is ValueError
        assert "exc_info" not in captured_records[-1]["extra"]

    def test_records_keep_the_callers_location(self, captured_records):
        logger.info("where am I")
        assert (
            captured_records[-1]["function"] == "test_records_keep_the_callers_location"
        )

    def test_bound_logger_keeps_the_conventions(self, captured_records):
        logger.bind(request="r1").info("bound %s", "value")
        record = captured_records[-1]
        assert record["message"] == "bound value"
        assert record["extra"]["request"] == "r1"

    def test_percent_arguments_are_still_redacted(self, captured_records):
        logger.info("login with password=%s", "CANARY-PW-424242")
        assert "CANARY-PW-424242" not in captured_records[-1]["message"]


_LOG_A_FAILURE_WITH_A_SECRET_LOCAL = """
from zephyrex.lib.Logging import logger

def check(password):
    raise ValueError("bad credentials")

try:
    check("CANARY-LOCAL-737373")
except ValueError:
    logger.exception("login failed")
"""


@pytest.mark.security
@pytest.mark.parametrize("log_format", ["text", "json"])
def test_a_traceback_never_prints_frame_locals(log_format):
    """loguru's default ``diagnose=True`` annotates each traceback frame with
    its local variables, which printed a user's password and bcrypt hash."""
    import os
    import subprocess
    from pathlib import Path

    src = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", _LOG_A_FAILURE_WITH_A_SECRET_LOCAL],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(src), "LOG_FORMAT": log_format},
    )
    assert "login failed" in result.stdout
    assert "CANARY-LOCAL-737373" not in result.stdout + result.stderr


@pytest.mark.security
@pytest.mark.parametrize(
    "url",
    [
        "postgresql://rpg:CANARY-db-pass@127.0.0.1:5432/rpg",
        "postgresql+asyncpg://canary:CANARY-db-pass@db/rpg?sslmode=require",
        "redis://:CANARY-db-pass@valkey:6379/0",
    ],
)
def test_log_redacts_a_urls_password(captured_log_output, url):
    """A database URL's password never reaches a log line, whether it is
    interpolated into the message (as a dict's repr) or bound as an extra."""
    logger.bind(target={"url": url}).info(
        f"Migration target database: {{'url': {url!r}}}"
    )
    output = captured_log_output.getvalue()
    assert "CANARY-db-pass" not in output
    assert "[REDACTED]@" in output
    assert url.split("://")[0] + "://" in output  # the rest stays readable


def test_a_level_no_handler_takes_is_never_formatted():
    """``logger.debug("…%s", row)`` at INFO rendered the row and built an
    ``opt()`` on every call, on the list/get hot paths (SF Data, 2026-12-04):
    below loguru's lowest handler level nothing is formatted now."""
    from types import SimpleNamespace

    from zephyrex.lib.Logging import StdlibCompatibleLogger

    rendered: list = []
    emitted: list = []

    class Row:
        def __str__(self) -> str:
            rendered.append(1)
            return "row"

    class Target:
        def log(self, level, message, *args, **kwargs):
            emitted.append((level, message))

    inner = SimpleNamespace(
        _core=SimpleNamespace(min_level=20),  # the lowest handler takes INFO
        opt=lambda **_: Target(),
        level=lambda name: SimpleNamespace(no={"NOTICE": 22}[name]),
    )
    wrapped = StdlibCompatibleLogger(inner)

    wrapped.debug("row %s", Row())
    wrapped.trace("row %s", Row())
    assert rendered == [] and emitted == []

    wrapped.info("row %s", Row())
    wrapped.log("NOTICE", "custom %s", "level")
    wrapped.log(10, "numeric %s", "debug")
    assert rendered == [1]
    assert emitted == [("INFO", "row row"), ("NOTICE", "custom level")]

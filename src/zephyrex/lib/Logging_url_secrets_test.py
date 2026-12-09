# SPDX-License-Identifier: AGPL-3.0-or-later
"""A bearer secret in a URL's query string (a verify link's ``?token=``)
never reaches a log line: the framework logger already scrubs
``token=<value>``, and uvicorn's access log, plain stdlib logging outside
the loguru patcher, is scrubbed the same way."""

from __future__ import annotations

import io
import logging
from typing import List

import pytest

from zephyrex.lib.Logging import logger, route_logs_to

SECRET = "s3cr3t-T0KEN-value_xyz"
PATH = f"/v1/auth/email-verification/redeem?token={SECRET}&next=/home"


def test_the_framework_logger_scrubs_a_query_token() -> None:
    target = io.StringIO()
    previous = route_logs_to(target)
    try:
        logger.warning("opened %s", PATH)
    finally:
        route_logs_to(previous)
    assert "opened /v1/auth/email-verification/redeem" in target.getvalue()
    assert SECRET not in target.getvalue()


def test_the_uvicorn_access_log_scrubs_a_query_token() -> None:
    uvicorn_logging = pytest.importorskip("uvicorn.logging")
    import zephyrex.lib.Logging  # noqa: F401  (installs the access-log filter)

    lines: List[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    handler = Capture()
    handler.setFormatter(
        uvicorn_logging.AccessFormatter(
            '%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False
        )
    )
    access = logging.getLogger("uvicorn.access")
    level = access.level
    access.addHandler(handler)
    access.setLevel(logging.INFO)
    try:
        # The record uvicorn's httptools/h11 protocols write per request.
        access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET", PATH, "1.1", 200)
    finally:
        access.removeHandler(handler)
        access.setLevel(level)
    [line] = lines
    assert "GET /v1/auth/email-verification/redeem?token=" in line
    assert "next=/home" in line
    assert SECRET not in line


def test_the_access_log_uvicorn_configures_for_run_scrubs_a_query_token() -> None:
    """As ``zephyrex.run`` starts uvicorn: the framework is imported (so the
    scrubber is on ``uvicorn.access``) before uvicorn's Config applies its
    logging dictConfig, which replaces the logger's handlers and levels but
    never its filters. A record for the redeem URL, formatted by the access
    handler that configuration installs, carries no token."""
    uvicorn_config = pytest.importorskip("uvicorn.config")
    import zephyrex.lib.Logging  # noqa: F401  (installs the access-log filter)

    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    try:
        # Config applies uvicorn's LOGGING_CONFIG when it is made.
        uvicorn_config.Config(
            "zephyrex.app:instance", factory=True, log_level="info", use_colors=False
        )
        access = logging.getLogger("uvicorn.access")
        assert access.handlers, "uvicorn configured no access handler"
        record = access.makeRecord(
            access.name,
            logging.INFO,
            __file__,
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("10.0.0.1:5000", "GET", PATH, "1.1", 200),
            None,
        )
        assert access.filter(record)
        lines = [handler.format(record) for handler in access.handlers]
    finally:
        for name, (handlers, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
            for handler in handlers:
                logger.addHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate
    for line in lines:
        assert "GET /v1/auth/email-verification/redeem?token=" in line
        assert SECRET not in line

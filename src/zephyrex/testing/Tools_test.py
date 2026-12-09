# SPDX-License-Identifier: AGPL-3.0-or-later
"""A test a host cannot run is skipped with its reason, never run against a
missing tool or a live service with an empty key, and the run counts it.

On 58133 (no sqlite3, xmlsec1 or ldapsearch) backup_restore's stream tests
failed, saml_consumer's errored 99 times and ldap_provider's failed; every
gate ran the live AI tests against the real APIs with an empty key, as
xfails that showed nothing (Zephyrex Server and SF Platform, 2026-12-08)."""

from types import SimpleNamespace
from typing import Any, List

import pytest

from zephyrex.testing.tools import (
    MISSING_TOOL,
    NO_CREDENTIALS,
    counted_skips,
    missing_tool_reason,
    no_credentials_reason,
    requires_tool,
    skip_reason,
    summary_line,
    tool_path,
)

ABSENT = "zephyrex-no-such-tool-anywhere"


class TestMissingTool:
    def test_a_missing_tool_skips_with_its_name(self):
        mark = requires_tool(ABSENT, "for the test")
        assert mark.mark.name == "skipif"
        assert mark.mark.args == (True,)
        assert mark.mark.kwargs["reason"] == f"missing tool: {ABSENT} (for the test)"

    def test_a_present_tool_runs(self):
        assert requires_tool("sh", "a shell").mark.args == (False,)
        assert tool_path("sh", "a shell").endswith("/sh")

    def test_a_fixture_that_finds_none_skips_its_test(self):
        with pytest.raises(pytest.skip.Exception) as skipped:
            tool_path(ABSENT, "for the test")
        assert skipped.value.msg == missing_tool_reason(ABSENT, "for the test")


def _skipped(reason: str) -> Any:
    return SimpleNamespace(longrepr=("x_test.py", 1, reason))


class TestCounting:
    def test_skips_are_counted_by_tool_and_by_provider(self):
        reports = [
            _skipped("Skipped: " + missing_tool_reason("xmlsec1", "signing")),
            _skipped("Skipped: " + missing_tool_reason("xmlsec1", "signing")),
            _skipped(missing_tool_reason("sqlite3", "dumps")),
            _skipped(no_credentials_reason("openai", "set OPENAI_API_KEY")),
            _skipped("Skipped: some other reason"),
        ]
        counts = counted_skips(skip_reason(r) for r in reports)
        assert counts == {
            MISSING_TOOL: {"sqlite3": 1, "xmlsec1": 2},
            NO_CREDENTIALS: {"openai": 1},
        }
        assert summary_line(counts) == (
            "skipped for missing tool: sqlite3=1, xmlsec1=2; "
            "skipped live: credentials not set: openai=1"
        )

    def test_the_line_is_printed_when_nothing_was_lost(self):
        assert summary_line(counted_skips([])) == (
            "skipped for missing tool: none; skipped live: credentials not set: none"
        )

    def test_the_root_conftest_prints_it(self):
        import conftest

        written: List[str] = []
        reporter = SimpleNamespace(
            stats={"skipped": [_skipped(missing_tool_reason("ldapsearch", "x"))]},
            write_line=written.append,
        )
        conftest.pytest_terminal_summary(reporter, 0, None)
        assert written == [
            "skipped for missing tool: ldapsearch=1; "
            "skipped live: credentials not set: none",
            "registry entries added by tests: none",
        ]


class TestLiveTests:
    def test_a_live_test_without_credentials_is_skipped_not_run(self, monkeypatch):
        """It was xfail(strict=False): still run, against the real API with an
        empty key."""
        import conftest

        monkeypatch.setitem(
            conftest.EXTERNAL_API_PROVIDER_ENV_VARS, "zephyrex_test_live", ["ZX_NOPE"]
        )
        monkeypatch.delenv("ZX_NOPE", raising=False)
        added: List[Any] = []
        item = SimpleNamespace(
            get_closest_marker=lambda name: (
                pytest.mark.external_api(provider="zephyrex_test_live").mark
                if name == "external_api"
                else None
            ),
            add_marker=added.append,
        )
        conftest.pytest_collection_modifyitems(None, [item])
        assert [m.mark.name for m in added] == ["skip"]
        reason = added[0].mark.kwargs["reason"]
        assert reason.startswith("live: credentials not set: zephyrex_test_live (")
        assert "ZX_NOPE" in reason

    def test_a_live_test_with_credentials_runs(self, monkeypatch):
        import conftest

        monkeypatch.setitem(
            conftest.EXTERNAL_API_PROVIDER_ENV_VARS, "zephyrex_test_live", ["ZX_SET"]
        )
        monkeypatch.setenv("ZX_SET", "1")
        added: List[Any] = []
        item = SimpleNamespace(
            get_closest_marker=lambda name: (
                pytest.mark.external_api(provider="zephyrex_test_live").mark
                if name == "external_api"
                else None
            ),
            add_marker=added.append,
        )
        conftest.pytest_collection_modifyitems(None, [item])
        assert added == []

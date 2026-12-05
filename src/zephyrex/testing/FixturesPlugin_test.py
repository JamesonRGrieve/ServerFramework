# SPDX-License-Identifier: AGPL-3.0-or-later
"""The framework's suite loads the packaged fixtures plugin consumers load."""

from typing import Any

import pytest


def test_framework_suite_runs_on_the_packaged_fixtures(
    request: pytest.FixtureRequest, server: Any
) -> None:
    """The fixtures consumers load are the ones this suite runs on, not a
    copy in the framework's conftest."""
    import conftest
    from zephyrex.testing import fixtures

    assert request.config.pluginmanager.get_plugin(fixtures.__name__) is fixtures
    for name in ("server", "mock_server", "isolated_server", "admin_a", "team_a"):
        assert not hasattr(conftest, name), f"conftest still defines {name}"
    assert fixtures.get_test_model_registry() is server.app.state.model_registry

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A test whose dependency failed is skipped, naming the failure (#171).

A test declares what it builds on with the marker pytest-dependency and
pytest-order share::

    @pytest.mark.dependency(name="test_create", scope="class")
    def test_create(self): ...

    @pytest.mark.dependency(depends=["test_create"], scope="class")
    def test_get(self): ...

``--order-dependencies`` (pytest-order) runs the dependency first. This
plugin then skips the dependent only when the dependency ran in this worker
and failed (its setup or its call), or was itself skipped behind a failure,
so a red run points at the one test to read rather than at every test
built on it. A dependency that passed, was skipped for its own reason (a
route the model does not have, a provider with no credentials), or did not
run in this worker (deselected, or on another xdist worker) does not stop
the dependent: it runs.

That last rule is where pytest-dependency differs, and why it is not used:
it skips a dependent unless its dependency passed, so a create test a model
skips by design (no create route) silently skips everything after it.

Names, as in pytest-dependency: the marker's ``name``; otherwise the test's
id inside the scope (``scope="class"``: ``test_get``; ``"module"``:
``Class::test_get``; ``"session"``: the whole node id). A parametrized test
answers to its base name as well, and fails it when any case fails. The
scope defaults to ``"module"``.
"""

from typing import Any, Dict, List, Optional, Tuple

import pytest

_SCOPES: Dict[str, Any] = {
    "session": pytest.Session,
    "package": pytest.Package,
    "module": pytest.Module,
    "class": pytest.Class,
}
_DEFAULT_SCOPE = "module"
# pytest-dependency's entry-point name.
PYTEST_DEPENDENCY = "dependency"

# (scope node id, name) -> the node id of the test that failed under it.
_FAILED: Dict[Tuple[str, str], str] = {}


def _scope_node(item: Any, scope: str) -> Optional[str]:
    node = item.getparent(_SCOPES[scope])
    return None if node is None else str(node.nodeid)


def _names(item: Any, scope: str) -> List[str]:
    """What a dependent in ``scope`` may call ``item``."""
    nodeid = str(item.nodeid)
    if scope in ("session", "package"):
        local = nodeid
    elif scope == "module":
        local = nodeid.split("::", 1)[-1]
    else:
        local = nodeid.split("::", 2)[-1]
    names = [local, local.split("[", 1)[0]]
    mark = item.get_closest_marker("dependency")
    if mark is not None and mark.kwargs.get("name"):
        names.append(str(mark.kwargs["name"]))
    return names


def _record_failure(item: Any, culprit: str) -> None:
    for scope in _SCOPES:
        node = _scope_node(item, scope)
        if node is None:
            continue
        for name in _names(item, scope):
            _FAILED.setdefault((node, name), culprit)


def failed_dependency(item: Any) -> Optional[Tuple[str, str]]:
    """``(dependency name, failed node id)`` for the first dependency of
    ``item`` that failed in this worker, or None."""
    mark = item.get_closest_marker("dependency")
    if mark is None:
        return None
    depends = mark.kwargs.get("depends") or ()
    scope = mark.kwargs.get("scope", _DEFAULT_SCOPE)
    if scope not in _SCOPES:
        raise pytest.UsageError(
            f"{item.nodeid}: dependency scope {scope!r} is not one of "
            f"{', '.join(_SCOPES)}"
        )
    node = _scope_node(item, scope)
    if node is None:
        return None
    for name in depends:
        culprit = _FAILED.get((node, str(name)))
        if culprit is not None:
            return str(name), culprit
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: Any) -> None:
    """pytest-dependency reads the same marker with the stricter rule, so
    with both loaded it would still skip a dependent of a skipped test.
    ``-p no:dependency`` in pytest.ini keeps it out; this keeps it out of a
    run that replaces addopts (the runner gates do)."""
    plugin = config.pluginmanager.get_plugin(PYTEST_DEPENDENCY)
    if plugin is not None:
        config.pluginmanager.unregister(plugin)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: Any) -> None:
    found = failed_dependency(item)
    if found is None:
        return
    name, culprit = found
    _record_failure(item, culprit)
    pytest.skip(f"depends on {name}, which failed: {culprit}")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    outcome = yield
    report = outcome.get_result()
    if report.when in ("setup", "call") and report.failed:
        _record_failure(item, str(item.nodeid))


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """One line, so a skip behind a failure is never silent. Each xdist
    worker keeps its own count; the controller prints what reached it."""
    skipped = [
        report
        for report in terminalreporter.stats.get("skipped", [])
        if "which failed:" in str(getattr(report, "longrepr", ""))
    ]
    if skipped:
        terminalreporter.write_line(
            f"skipped behind a failed dependency: {len(skipped)}"
        )

# SPDX-License-Identifier: AGPL-3.0-or-later
"""The harness puts ``sys.path`` back after a test, a module or a module's
import that changed it, and fails that one: the package directory left on
``sys.path`` once failed Migration_paths_test, far from the test that left
it, on whichever worker ran both."""

import sys

import pytest

from zephyrex.testing import syspath

ENTRY = "/nonexistent/zephyrex-syspath-guard"


def test_an_unchanged_path_is_no_change() -> None:
    assert syspath.change(["a", "b"], ["a", "b"]) is None


def test_a_change_names_what_was_added_and_removed() -> None:
    assert (
        syspath.change(["a", "b"], ["c", "a"])
        == "added ['c'] and removed ['b'] on sys.path"
    )
    assert syspath.change(["a", "b"], ["b", "a"]) == "reordered sys.path"


def test_leaving_an_entry_fails_and_the_path_is_put_back() -> None:
    before = list(sys.path)
    with pytest.raises(pytest.fail.Exception, match="added"):
        with syspath.kept("this block"):
            sys.path.insert(0, ENTRY)
    assert sys.path == before


def test_removing_an_entry_fails_and_the_path_is_put_back() -> None:
    before = list(sys.path)
    with pytest.raises(pytest.fail.Exception, match="removed"):
        with syspath.kept("this block"):
            sys.path.remove(before[-1])
    assert sys.path == before


def test_an_entry_taken_out_again_passes() -> None:
    with syspath.kept("this block"):
        sys.path.insert(0, ENTRY)
        sys.path.remove(ENTRY)


def test_the_harness_guards_every_test_and_module(
    request: pytest.FixtureRequest,
) -> None:
    assert "_test_leaves_sys_path_alone" in request.fixturenames
    assert "_module_leaves_sys_path_alone" in request.fixturenames


def test_the_guard_is_on_here_and_can_be_turned_off(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request.config.getini(syspath.INI) is True
    assert syspath.enabled(request.config)
    for off in ("0", "false", "Off"):
        monkeypatch.setenv(syspath.ENV, off)
        assert not syspath.enabled(request.config)
    monkeypatch.setenv(syspath.ENV, "1")
    assert syspath.enabled(request.config)

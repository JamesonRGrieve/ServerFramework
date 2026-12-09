# SPDX-License-Identifier: AGPL-3.0-or-later
"""A row redactor runs on every row of its table converted for output, sees
the reader the conversion is for, and leaves no reader behind it.

``obj_to_dict`` looks a converted row's table up among the registered
redactors: a table with none costs that one lookup and is returned as built.
``db_to_return_type(..., reader=...)`` names the reader for the conversion
only: the context is reset afterwards, after a failure too, so a reused task
never reads as an earlier request's requester."""

from typing import Any, Dict, List, Optional

import pytest

from zephyrex.database.AbstractDatabaseEntity import current_reader, db_to_return_type
from zephyrex.pydantic2 import registry_utils
from zephyrex.pydantic2.registry_utils import obj_to_dict, register_row_redactor


class _Row:
    __tablename__ = "redactor_test_rows"

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


class _Plain:
    __tablename__ = "redactor_test_plain"

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


@pytest.fixture
def seen_readers(monkeypatch: pytest.MonkeyPatch) -> List[Optional[str]]:
    monkeypatch.setattr(registry_utils, "_row_redactors", {})
    seen: List[Optional[str]] = []

    def redact(row: Dict[str, Any]) -> Dict[str, Any]:
        reader = current_reader()
        seen.append(reader.requester_id if reader else None)
        return {**row, "secret": None}

    register_row_redactor("redactor_test_rows", redact)
    return seen


def test_the_redactor_runs_on_its_rows_nested_ones_included(seen_readers) -> None:
    row = _Row(id="r1", secret="s1", child=_Row(id="r2", secret="s2"))

    converted: Any = db_to_return_type(row, "dict", reader=("reader-1", object()))

    assert converted["secret"] is None
    assert converted["child"]["secret"] is None
    assert seen_readers == ["reader-1", "reader-1"]


def test_a_table_without_a_redactor_is_returned_as_built(seen_readers) -> None:
    assert obj_to_dict(_Plain(id="p1", secret="kept")) == {
        "id": "p1",
        "secret": "kept",
    }
    assert seen_readers == []


def test_no_reader_is_left_after_a_conversion(seen_readers) -> None:
    db_to_return_type(_Row(id="r1", secret="s"), "dict", reader=("reader-1", object()))

    assert current_reader() is None


def test_no_reader_is_left_after_a_failed_conversion(
    seen_readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(row: Dict[str, Any]) -> Dict[str, Any]:
        raise RuntimeError("redactor failed")

    register_row_redactor("redactor_test_rows", fail)

    with pytest.raises(RuntimeError):
        db_to_return_type(_Row(id="r1"), "dict", reader=("reader-1", object()))

    assert current_reader() is None


def test_a_conversion_without_a_reader_reads_as_no_one(seen_readers) -> None:
    obj_to_dict(_Row(id="r1", secret="s"))

    assert seen_readers == [None]

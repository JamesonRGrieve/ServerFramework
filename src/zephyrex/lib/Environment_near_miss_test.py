# SPDX-License-Identifier: AGPL-3.0-or-later
"""The typo scan of the environment (2026-12-05, B7). It runs in every
process at import and compared every variable with every settings field by
full Levenshtein: 31 ms of CPU with 21 variables and 289 ms with 171 on the
runner. It now compares only fields within two characters of the
variable's length, with a bounded distance; what it warns is unchanged."""

from __future__ import annotations

import random
import string
from typing import Any, Callable, List, Tuple

import pytest

from zephyrex.lib import Environment
from zephyrex.lib.Environment import (
    AppSettings,
    _edit_distance,
    _warn_near_miss_env_vars,
    _within_edit_distance,
)


def _random_pairs(n: int, seed: int = 7) -> List[Tuple[str, str]]:
    rng = random.Random(seed)
    alphabet = "ABCDE_"
    pairs = []
    for _ in range(n):
        a = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 9)))
        b = list(a)
        for _ in range(rng.randint(0, 4)):
            op = rng.choice("ids")
            if op == "i":
                b.insert(rng.randint(0, len(b)), rng.choice(alphabet))
            elif op == "d" and b:
                b.pop(rng.randrange(len(b)))
            elif b:
                b[rng.randrange(len(b))] = rng.choice(alphabet)
        pairs.append((a, "".join(b)))
    return pairs


@pytest.mark.parametrize("limit", [0, 1, 2, 3])
def test_bounded_distance_agrees_with_levenshtein(limit):
    for a, b in _random_pairs(3000, seed=limit):
        assert _within_edit_distance(a, b, limit) == (_edit_distance(a, b) <= limit), (
            a,
            b,
        )


@pytest.mark.parametrize(
    "a, b, expected",
    [
        ("", "", True),
        ("", "AB", True),
        ("", "ABC", False),
        ("DATABASE_PORT", "DATABASE_PORT", True),
        ("DATABSE_PORT", "DATABASE_PORT", True),
        ("DATABASE_PROT", "DATABASE_PORT", True),
        ("DATABASE_PRT", "DATABASE_PORT", True),
        ("DATABASE_HOST", "DATABASE_PORT", True),  # H->P, S->R
        ("DATABASE_HOST", "DATABASE_NAME", False),
        ("X" * 40, "Y" * 40, False),
    ],
)
def test_bounded_distance_cases(a, b, expected):
    assert _within_edit_distance(a, b) is expected
    assert _within_edit_distance(b, a) is expected


class _Recorder:
    def __init__(self) -> None:
        self.warnings: List[Tuple[Any, ...]] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(args)


def _scan(monkeypatch, environ: dict) -> List[Tuple[Any, ...]]:
    recorder = _Recorder()
    monkeypatch.setattr(Environment, "_env_logger", recorder)
    monkeypatch.setattr(Environment.os, "environ", dict(environ))
    _warn_near_miss_env_vars()
    return recorder.warnings


def test_a_typo_warns_once_naming_the_field(monkeypatch):
    assert _scan(monkeypatch, {"DATABSE_PORT": "1"}) == [
        ("DATABSE_PORT", "DATABASE_PORT")
    ]


def test_fields_unrelated_variables_and_private_names_are_quiet(monkeypatch):
    assert (
        _scan(
            monkeypatch,
            {
                "DATABASE_PORT": "1",
                "PATH": "/bin",
                "SOME_UNRELATED_SETTING_NAME": "x",
                "_DATABSE_PORT": "1",
            },
        )
        == []
    )


def test_the_same_warnings_as_the_full_comparison(monkeypatch):
    """Parity with the old all-pairs scan over typos of every field."""
    rng = random.Random(11)
    fields = sorted(AppSettings.model_fields)
    environ = {}
    for name in fields:
        i = rng.randrange(len(name))
        typo = name[:i] + rng.choice(string.ascii_uppercase) + name[i + 1 :]
        environ[typo] = "x"
    environ.update({f"ZX_NOISE_{i:03d}": "x" for i in range(100)})
    expected = sorted(
        var
        for var in environ
        if var not in fields
        and not var.startswith("_")
        and any(
            abs(len(var) - len(f)) <= 3 and _edit_distance(var, f) <= 2 for f in fields
        )
    )
    warned = _scan(monkeypatch, environ)
    assert sorted(var for var, _ in warned) == expected
    for var, field in warned:
        assert _edit_distance(var, field) <= 2


def test_only_fields_of_a_near_length_are_compared(monkeypatch):
    compared: List[Tuple[str, str]] = []
    real: Callable[[str, str, int], bool] = Environment._within_edit_distance

    def recording(a: str, b: str, limit: int = 2) -> bool:
        compared.append((a, b))
        return real(a, b, limit)

    monkeypatch.setattr(Environment, "_within_edit_distance", recording)
    _scan(monkeypatch, {f"ZX_NOISE_VARIABLE_{i:03d}": "x" for i in range(50)})
    assert compared
    assert all(abs(len(a) - len(b)) <= 2 for a, b in compared)

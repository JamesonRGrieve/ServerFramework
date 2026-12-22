# SPDX-License-Identifier: AGPL-3.0-or-later
"""The environment the suite's conftest sets for every test."""

import os
import subprocess
import sys
from pathlib import Path

import bcrypt
import pytest

# bcrypt's lowest cost factor.
LOWEST_BCRYPT_COST = 4


def test_suite_hashes_passwords_at_bcrypt_lowest_cost() -> None:
    """Every hash the suite makes, the sign-in dummy included, is at the
    lowest cost: the production cost spends about a quarter of a second on
    each hash and each check."""
    from zephyrex.logic.BLL_Auth._shared import _BCRYPT_ROUNDS, _DUMMY_BCRYPT_HASH

    assert _BCRYPT_ROUNDS == LOWEST_BCRYPT_COST
    assert _DUMMY_BCRYPT_HASH.startswith(b"$2b$04$")


def test_lowest_cost_hash_still_verifies() -> None:
    hashed = bcrypt.hashpw(b"testpassword1", bcrypt.gensalt(rounds=LOWEST_BCRYPT_COST))
    assert bcrypt.checkpw(b"testpassword1", hashed)
    assert not bcrypt.checkpw(b"testpassword2", hashed)


# Importing BLL_Auth in a fresh interpreter takes a few seconds; bounded well
# above that for a loaded runner.
_IMPORT_TIMEOUT_SECONDS = 300


@pytest.mark.timeout(_IMPORT_TIMEOUT_SECONDS + 60)  # above the import's own limit
def test_dummy_hash_is_at_production_cost_without_the_suite_setting() -> None:
    """The timing defence holds where nothing sets BCRYPT_ROUNDS: the
    unknown-user dummy is hashed at the production cost."""
    src = Path(__file__).resolve().parents[2]
    environment = {k: v for k, v in os.environ.items() if k != "BCRYPT_ROUNDS"}
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(src), environment.get("PYTHONPATH", "")]
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from zephyrex.logic.BLL_Auth._shared import _DUMMY_BCRYPT_HASH;"
            "print(_DUMMY_BCRYPT_HASH[:7].decode())",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=_IMPORT_TIMEOUT_SECONDS,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "$2b$12$"


def test_plugin_defaults_bcrypt_cost_only_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zephyrex.testing.fixtures import default_test_environment

    monkeypatch.delenv("BCRYPT_ROUNDS", raising=False)
    default_test_environment()
    assert os.environ["BCRYPT_ROUNDS"] == "4"

    monkeypatch.setenv("BCRYPT_ROUNDS", "10")
    default_test_environment()
    assert os.environ["BCRYPT_ROUNDS"] == "10"

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Production refuses to start without ``FRAMEWORK_FERNET_KEY`` when the
framework core encrypts secrets at rest.

The boot check required the key only when a loaded extension referenced
``SecretEncryption``. The core does too (a provider instance's write-only
settings are sealed with ``encrypt_secret``), so a production or staging
deployment loading none of those extensions started without a key, then
answered its first secret write with a 500 (``MissingFernetKeyError``: it
failed closed, never stored plaintext). It now refuses to start, naming
the core modules. Development with ``ALLOW_PLAINTEXT_SECRETS`` still
starts."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

import zephyrex

# The tree under test, not an installed copy: the child gets its path.
SOURCE_ROOT = str(Path(zephyrex.__file__).resolve().parent.parent)


def _environment(name: str, **overrides: str) -> Dict[str, str]:
    """A well-configured process environment for ``name``, without a key."""
    base = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": SOURCE_ROOT,
        "ENVIRONMENT": name,
        "ROOT_API_KEY": "k" * 40,
        "JWT_SECRET": "s" * 40,
        "DATABASE_TYPE": "postgresql",
        "DATABASE_PASSWORD": "not-the-default",
        "DATABASE_SSL": "disable",
        "ALLOW_PLAINTEXT_DATABASE": "true",
        "ALLOWED_DOMAINS": "https://example.app",
        # Loads no extension that encrypts: only the core needs the key.
        "APP_EXTENSIONS": "metadata",
    }
    base.update(overrides)
    return base


def _start(
    environment: Dict[str, str], cwd: Path
) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-c", "import zephyrex.lib.Environment"],
        env=environment,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_core_s_encrypting_modules_are_found() -> None:
    from zephyrex.lib.Environment import _discover_core_encryption_users

    users = _discover_core_encryption_users()
    assert "logic/BLL_Providers.py" in users
    # The helper and the settings name it without encrypting anything.
    assert "lib/SecretEncryption.py" not in users
    assert "lib/Environment.py" not in users
    assert not any(user.startswith("extensions/") for user in users)
    assert not any(user.endswith("_test.py") for user in users)


@pytest.mark.parametrize("name", ["production", "staging"])
def test_production_without_a_key_refuses_to_start(tmp_path: Path, name: str) -> None:
    started = _start(_environment(name), tmp_path)
    assert started.returncode != 0
    assert "FRAMEWORK_FERNET_KEY" in started.stderr
    assert "logic/BLL_Providers.py" in started.stderr


@pytest.mark.parametrize("name", ["production", "staging"])
def test_production_with_a_key_starts(tmp_path: Path, name: str) -> None:
    started = _start(_environment(name, FRAMEWORK_FERNET_KEY="x" * 44), tmp_path)
    assert started.returncode == 0, started.stderr


def test_development_with_plaintext_allowed_starts_without_a_key(
    tmp_path: Path,
) -> None:
    started = _start(
        _environment("development", ALLOW_PLAINTEXT_SECRETS="true"), tmp_path
    )
    assert started.returncode == 0, started.stderr

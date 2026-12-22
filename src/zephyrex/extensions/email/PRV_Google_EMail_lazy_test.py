# SPDX-License-Identifier: AGPL-3.0-or-later
"""Discovering the email providers does not import the Gmail client.

``PRV_Google_EMail`` imported ``googleapiclient`` at module level, and
provider discovery imports every ``PRV_`` module on every boot. Importing
``googleapiclient`` runs ``google.api_core``'s Python-version check, which
scans every installed distribution
(``importlib.metadata.packages_distributions()``): 1.7-1.9 s of CPU at each
start, for a provider most deployments never configure. The client is now
imported by the call that builds the Gmail service."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from zephyrex.extensions.email.PRV_Google_EMail import (
    GoogleProvider,
    _google_available,
)

SRC = Path(__file__).resolve().parents[3]
_PROBE_TIMEOUT_SECONDS = 600
# The per-test hang guard (300 s) must sit above the probe's own limit,
# or a probe slowed by a loaded runner is failed as a hang before its
# timeout can speak (zxs-full-17).

PROBE = """
import sys

import zephyrex.app
from zephyrex.extensions.email.EXT_EMail import EXT_EMail

names = sorted(provider.__name__ for provider in EXT_EMail.providers)
print("google discovered:", "GoogleProvider" in names)
print("googleapiclient loaded:", "googleapiclient" in sys.modules)
"""


@pytest.mark.timeout(_PROBE_TIMEOUT_SECONDS + 60)
def test_discovery_does_not_import_the_gmail_client(tmp_path):
    pytest.importorskip("googleapiclient")
    script = tmp_path / "zx_gmail_probe.py"
    script.write_text(PROBE, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), *sys.path])}
    done = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_SECONDS,
        cwd=tmp_path,
        env=env,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    assert "google discovered: True" in done.stdout, done.stdout
    assert "googleapiclient loaded: False" in done.stdout, done.stdout


def test_the_client_is_found_without_importing_it():
    pytest.importorskip("googleapiclient")
    pytest.importorskip("google.oauth2")
    assert _google_available()


def test_the_gmail_service_still_builds():
    pytest.importorskip("googleapiclient")
    service = GoogleProvider._build_service("ya29.test-token")
    assert callable(service.users)


def test_a_missing_client_reports_unavailable(monkeypatch):
    from zephyrex.extensions.email import PRV_Google_EMail as module

    monkeypatch.setattr(module, "_GOOGLE_MODULES", ("zx_no_such_client_module",))
    assert not module._google_available()
    monkeypatch.setattr(module, "_GOOGLE_MODULES", ("zx_no_such_namespace.oauth2",))
    assert not module._google_available()

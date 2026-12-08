# SPDX-License-Identifier: AGPL-3.0-or-later
"""The operator's stdio servers file: read once until it changes, and never
shown to a user.

- A servers file that could not be used was reported with the error's own
  text, which can carry the file's path or a piece of its JSON, to whoever
  called the ability. The detail is now logged and the caller is told only
  that the file cannot be used.
- The file was read and parsed on every call. It is now kept until its
  modification time or size changes."""

import json
import os

import pytest

from zephyrex.extensions.ExternalErrors import TransientExternalError
from zephyrex.extensions.mcp_client import PRV_Stdio
from zephyrex.extensions.mcp_client.PRV_Stdio import (
    SERVERS_FILE_ENV,
    PRV_Stdio_MCPClient,
)

SECRET_FRAGMENT = "token-in-the-operators-file"


@pytest.fixture
def instance(provider_instance):
    return provider_instance(PRV_Stdio_MCPClient, settings={"server": "echo"})


def test_a_broken_file_is_not_shown_to_the_caller(instance, tmp_path, set_env):
    declared = tmp_path / "private-mcp.json"
    declared.write_text('{"mcpServers": {"echo": "' + SECRET_FRAGMENT)
    set_env(SERVERS_FILE_ENV, str(declared))
    with pytest.raises(TransientExternalError) as refused:
        PRV_Stdio_MCPClient.parameters(instance)
    told = str(refused.value)
    assert "cannot be used" in told
    assert SECRET_FRAGMENT not in told and "private-mcp" not in told


def test_the_file_is_parsed_once_until_it_changes(
    instance, tmp_path, set_env, monkeypatch
):
    declared = tmp_path / "mcp.json"
    declared.write_text(json.dumps({"mcpServers": {"echo": {"command": "first"}}}))
    set_env(SERVERS_FILE_ENV, str(declared))
    parsed = []
    real = json.loads

    def counted(text, *args, **kwargs):
        parsed.append(text)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(PRV_Stdio.json, "loads", counted)
    assert PRV_Stdio_MCPClient.parameters(instance).command == "first"
    assert PRV_Stdio_MCPClient.parameters(instance).command == "first"
    assert len(parsed) == 1
    declared.write_text(
        json.dumps({"mcpServers": {"echo": {"command": "second-longer"}}})
    )
    stat = declared.stat()
    os.utime(declared, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert PRV_Stdio_MCPClient.parameters(instance).command == "second-longer"
    assert len(parsed) == 2

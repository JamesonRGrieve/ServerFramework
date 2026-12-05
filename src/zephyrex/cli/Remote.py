# SPDX-License-Identifier: AGPL-3.0-or-later
"""``--remote URL``: commands sent to a running server's REST API with the
root key (``X-API-Key``) instead of run in-process."""

from __future__ import annotations

import ipaddress
from typing import Any, Dict, Mapping, Optional

import httpx

from zephyrex.cli.Context import (
    REMOTE_KEY_ENV,
    CLIError,
    ExitCode,
    exit_code_for_status,
)

REMOTE_TIMEOUT_SECONDS = 60.0
LOOPBACK_NAMES = frozenset({"localhost"})


def key_travels_safely(url: httpx.URL) -> bool:
    """Whether the root key may be sent to ``url``: over https, or over plain
    http only to this machine (loopback). A plain-http remote would send the
    root key in clear text."""
    if url.scheme == "https":
        return True
    if url.scheme != "http":
        return False
    host = (url.host or "").lower().rstrip(".")
    if host in LOOPBACK_NAMES or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RemoteClient:
    """A REST session against one server. Each call answers the response's
    payload with its one-key envelope (``{"team": {...}}``) unwrapped, or
    raises ``CLIError`` carrying the status's exit code."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.last_etag: Optional[str] = None
        self.last_status: Optional[int] = None
        # Why every call is refused before anything is sent (connect's check).
        self.refusal: Optional[str] = None

    @classmethod
    def connect(cls, url: str, key: str) -> "RemoteClient":
        """A client for ``url``; with no key, or a URL the key may not travel
        to (:func:`key_travels_safely`), it refuses its first call."""
        headers = {"Accept": "application/json"}
        if key:
            headers["X-API-Key"] = key
        client = cls(
            httpx.Client(
                base_url=url.rstrip("/"),
                headers=headers,
                timeout=REMOTE_TIMEOUT_SECONDS,
            )
        )
        if not key_travels_safely(client.http.base_url):
            client.refusal = (
                "--remote sends the root key: use an https:// URL"
                " (plain http only to localhost)"
            )
        return client

    def call(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        raw: bool = False,
    ) -> Any:
        """The response payload, its envelope unwrapped (``raw``: as sent,
        for a body with several keys such as a 207's per-item report)."""
        if "X-API-Key" not in self.http.headers:
            raise CLIError(
                ExitCode.USAGE, f"--remote needs the root key in {REMOTE_KEY_ENV}"
            )
        if self.refusal:
            raise CLIError(ExitCode.USAGE, self.refusal)
        try:
            response = self.http.request(
                method,
                path,
                json=body,
                params={k: v for k, v in (params or {}).items() if v is not None},
                headers=dict(headers or {}),
            )
        except httpx.HTTPError as err:
            raise CLIError(ExitCode.ERROR, f"{method} {path} failed: {err}")
        payload = _json(response)
        self.last_etag = response.headers.get("ETag")
        self.last_status = response.status_code
        if response.status_code >= 400:
            detail = (
                payload.get("detail", payload) if isinstance(payload, dict) else payload
            )
            raise CLIError(
                exit_code_for_status(response.status_code),
                f"{method} {path} answered {response.status_code}",
                {
                    "status": response.status_code,
                    "detail": detail,
                    "etag": response.headers.get("ETag"),
                },
            )
        return payload if raw else unwrap(payload)


def unwrap(payload: Any) -> Any:
    """The envelope's payload: ``{"team": {...}, "_links": …}`` -> ``{...}``
    (the one key beside HAL's ``_``-keys), ``{"teams": [...], <pagination>}``
    -> ``[...]`` (the one list-valued key); anything else as it is."""
    if not isinstance(payload, dict):
        return payload
    keys = [k for k in payload if not k.startswith("_")]
    if len(keys) == 1:
        return payload[keys[0]]
    lists = [k for k in keys if isinstance(payload[k], list)]
    return payload[lists[0]] if len(lists) == 1 else payload


def _json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text

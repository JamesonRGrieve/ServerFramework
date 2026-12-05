# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mail connections that go only to checked addresses.

A user's or team's mail instance names its own servers, and the SSRF guard
keeps those off the server's own network. Checking a host with one lookup
and connecting with another lets a name answer each differently (DNS
rebinding), so a guarded instance's SMTP and IMAP connections resolve the
host once, check every address and connect only to a checked one
(:func:`zephyrex.lib.ProviderHTTPClient.pinned_socket`). TLS still names
the host, so the certificate is verified against it, not the address."""

from __future__ import annotations

import asyncio
import imaplib
import poplib
import smtplib
import socket
import ssl
from typing import Any, Optional, Tuple, cast

from zephyrex.lib.ProviderHTTPClient import pinned_socket

# The config key an instance's bonded settings carry when its connections
# are checked: a user's or team's instance, not the operator's.
GUARDED = "guarded"


class PinnedSMTP(smtplib.SMTP):
    """``smtplib.SMTP`` connecting to a checked address of its host."""

    def _get_socket(self, host: Any, port: Any, timeout: Any) -> socket.socket:
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        source = cast(Optional[Tuple[str, int]], self.source_address)
        return pinned_socket(host, port, timeout, source)


def _imap_socket(connection: imaplib.IMAP4, timeout: Any) -> socket.socket:
    if timeout is not None and not timeout:
        raise ValueError("Non-blocking socket (timeout=0) is not supported")
    return pinned_socket(connection.host, connection.port, timeout)


class PinnedIMAP4(imaplib.IMAP4):
    """``imaplib.IMAP4`` connecting to a checked address of its host."""

    def _create_socket(self, timeout: Any) -> socket.socket:
        return _imap_socket(self, timeout)


class PinnedIMAP4_SSL(imaplib.IMAP4_SSL):
    """``imaplib.IMAP4_SSL`` connecting to a checked address of its host,
    the TLS handshake naming the host."""

    def _create_socket(self, timeout: Any) -> socket.socket:
        sock = _imap_socket(self, timeout)
        wrapped: socket.socket = self.ssl_context.wrap_socket(
            sock, server_hostname=self.host
        )
        return wrapped


class PinnedPOP3(poplib.POP3):
    """``poplib.POP3`` connecting to a checked address of its host."""

    def _create_socket(self, timeout: Any) -> socket.socket:
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        return pinned_socket(self.host, self.port, timeout)


class PinnedPOP3_SSL(poplib.POP3_SSL):
    """``poplib.POP3_SSL`` connecting to a checked address of its host,
    the TLS handshake naming the host."""

    def _create_socket(self, timeout: Any) -> socket.socket:
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        sock = pinned_socket(self.host, self.port, timeout)
        context: ssl.SSLContext = getattr(self, "context")  # Not in the stubs.
        wrapped: socket.socket = context.wrap_socket(sock, server_hostname=self.host)
        return wrapped


def pop3_class(guarded: bool, ssl: bool) -> type[poplib.POP3]:
    if ssl:
        return PinnedPOP3_SSL if guarded else poplib.POP3_SSL
    return PinnedPOP3 if guarded else poplib.POP3


def smtp_class(guarded: bool) -> type[smtplib.SMTP]:
    return PinnedSMTP if guarded else smtplib.SMTP


def imap_class(guarded: bool, ssl: bool) -> type[imaplib.IMAP4]:
    if ssl:
        return PinnedIMAP4_SSL if guarded else imaplib.IMAP4_SSL
    return PinnedIMAP4 if guarded else imaplib.IMAP4


async def smtp_target(
    host: str, port: int, guarded: bool, timeout: Optional[float] = 60.0
) -> dict[str, Any]:
    """The connection arguments for ``aiosmtplib``: the host and port as
    they are, or, for a guarded instance, a socket already connected to a
    checked address, with the host kept for STARTTLS's certificate check."""
    if not guarded:
        return {"hostname": host, "port": port}
    sock = await asyncio.to_thread(pinned_socket, host, port, timeout)
    return {"hostname": host, "sock": sock}

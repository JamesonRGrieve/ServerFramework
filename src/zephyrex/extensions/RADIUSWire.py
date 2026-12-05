# SPDX-License-Identifier: AGPL-3.0-or-later
"""The RADIUS wire format both sides read before they trust a packet.

``radius_provider`` (the server) and ``radius_consumer`` (the client) each
decide whether to read a datagram from its raw bytes, before pyrad decodes
anything: its header and stated length (RFC 2865 §3), its attributes'
type-length-value framing, and its Message-Authenticator, the HMAC-MD5 that
RFC 3579 §3.2 defines and the Blast-RADIUS mitigation (CVE-2024-3596)
requires. This module is that one reading; every malformed input raises
:class:`MalformedPacket` and nothing else.
"""

from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass
from typing import List, Tuple

HEADER_LENGTH = 20
# RFC 2865 §3: the largest packet a RADIUS peer sends or accepts.
MAX_PACKET_LENGTH = 4096
AUTHENTICATOR_LENGTH = 16
ATTRIBUTE_HEADER_LENGTH = 2
MESSAGE_AUTHENTICATOR = 80


class MalformedPacket(ValueError):
    """A datagram that is not a well-formed RADIUS packet."""


@dataclass(frozen=True)
class RawAttribute:
    """One attribute: ``offset`` of its type octet in the packet."""

    offset: int
    type: int
    value: bytes

    @property
    def value_offset(self) -> int:
        return self.offset + ATTRIBUTE_HEADER_LENGTH


def packet_header(datagram: bytes) -> Tuple[int, int, bytes, bytes]:
    """``(code, identifier, authenticator, packet)`` of a datagram, the
    packet cut to the length its header states (RFC 2865 §3: octets past
    it are padding)."""
    if len(datagram) < HEADER_LENGTH:
        raise MalformedPacket("a datagram shorter than a RADIUS header")
    code, identifier, length = struct.unpack("!BBH", datagram[:4])
    if not HEADER_LENGTH <= length <= min(len(datagram), MAX_PACKET_LENGTH):
        raise MalformedPacket("a packet whose Length is wrong")
    return code, identifier, datagram[4:HEADER_LENGTH], datagram[:length]


def raw_attributes(packet: bytes) -> List[RawAttribute]:
    """The attributes after the header, framing checked."""
    attributes: List[RawAttribute] = []
    offset = HEADER_LENGTH
    while offset < len(packet):
        if offset + ATTRIBUTE_HEADER_LENGTH > len(packet):
            raise MalformedPacket("a truncated attribute")
        kind, length = packet[offset], packet[offset + 1]
        if length < ATTRIBUTE_HEADER_LENGTH or offset + length > len(packet):
            raise MalformedPacket("an attribute with a bad length")
        attributes.append(
            RawAttribute(
                offset, kind, packet[offset + ATTRIBUTE_HEADER_LENGTH : offset + length]
            )
        )
        offset += length
    return attributes


def message_authenticators(packet: bytes) -> List[RawAttribute]:
    """Every Message-Authenticator in ``packet`` (a valid one is alone)."""
    return [a for a in raw_attributes(packet) if a.type == MESSAGE_AUTHENTICATOR]


def message_authenticator(
    secret: bytes, packet: bytes, authenticator: bytes, attribute: RawAttribute
) -> bytes:
    """The HMAC-MD5, under ``secret``, of ``packet`` with ``authenticator``
    in its header and ``attribute``'s value zeroed (RFC 3579 §3.2). A
    request is signed over its own Request Authenticator; a reply over the
    request's."""
    start = attribute.value_offset
    signed = (
        packet[:4]
        + authenticator
        + packet[HEADER_LENGTH:start]
        + bytes(AUTHENTICATOR_LENGTH)
        + packet[start + AUTHENTICATOR_LENGTH :]
    )
    return hmac.new(secret, signed, hashlib.md5).digest()


def signed_by(
    secret: bytes, packet: bytes, authenticator: bytes, attribute: RawAttribute
) -> bool:
    """Whether ``attribute`` is a well-formed Message-Authenticator that
    verifies; a constant-time comparison."""
    if len(attribute.value) != AUTHENTICATOR_LENGTH:
        return False
    expected = message_authenticator(secret, packet, authenticator, attribute)
    return hmac.compare_digest(expected, attribute.value)

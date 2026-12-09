# SPDX-License-Identifier: AGPL-3.0-or-later
"""The RADIUS wire format both sides read before they trust a packet.

``radius_provider`` (the server) and ``radius_consumer`` (the client) each
decide whether to read a datagram from its raw bytes, before pyrad decodes
anything: its header and stated length (RFC 2865 §3), its attributes'
type-length-value framing, and its Message-Authenticator, the HMAC-MD5 that
RFC 3579 §3.2 defines and the Blast-RADIUS mitigation (CVE-2024-3596)
requires. This module is that one reading; every malformed input raises
:class:`MalformedPacket` and nothing else.

It also holds the attributes both sides read and write
(:data:`DICTIONARY_TEXT`, FreeRADIUS format; RFC 2865, 2868, 3162, 3579),
parsed once by :func:`radius_dictionary`. User-Password and CHAP-Password
are octets: the client hides the password itself before adding it, and the
server is handed the obfuscated bytes as sent.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, List, Tuple

HEADER_LENGTH = 20
# RFC 2865 §3: the largest packet a RADIUS peer sends or accepts.
MAX_PACKET_LENGTH = 4096
AUTHENTICATOR_LENGTH = 16
ATTRIBUTE_HEADER_LENGTH = 2
MESSAGE_AUTHENTICATOR = 80


DICTIONARY_TEXT = """\
ATTRIBUTE User-Name 1 string
ATTRIBUTE User-Password 2 octets
ATTRIBUTE CHAP-Password 3 octets
ATTRIBUTE NAS-IP-Address 4 ipaddr
ATTRIBUTE NAS-Port 5 integer
ATTRIBUTE Service-Type 6 integer
ATTRIBUTE Filter-Id 11 string
ATTRIBUTE Reply-Message 18 string
ATTRIBUTE State 24 octets
ATTRIBUTE Class 25 octets
ATTRIBUTE Session-Timeout 27 integer
ATTRIBUTE Called-Station-Id 30 string
ATTRIBUTE Calling-Station-Id 31 string
ATTRIBUTE NAS-Identifier 32 string
ATTRIBUTE Proxy-State 33 octets
ATTRIBUTE NAS-Port-Type 61 integer
ATTRIBUTE Tunnel-Type 64 integer
ATTRIBUTE Tunnel-Medium-Type 65 integer
ATTRIBUTE EAP-Message 79 octets
ATTRIBUTE Message-Authenticator 80 octets
ATTRIBUTE Tunnel-Private-Group-Id 81 string
ATTRIBUTE NAS-IPv6-Address 95 ipv6addr
VALUE Tunnel-Type VLAN 13
VALUE Tunnel-Medium-Type IEEE-802 6
"""


@lru_cache(maxsize=1)
def radius_dictionary() -> Any:
    """The parsed dictionary (a ``pyrad.dictionary.Dictionary``), built
    once: packets only read it."""
    from pyrad.dictionary import Dictionary

    return Dictionary(io.StringIO(DICTIONARY_TEXT))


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

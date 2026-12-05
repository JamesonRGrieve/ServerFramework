# SPDX-License-Identifier: AGPL-3.0-or-later
"""The RADIUS wire format both sides share, fuzzed.

Whatever arrives, the server's reading raises ``MalformedPacket`` or
returns, and the client's raises ``DiscardedReply`` or returns a verified
packet: no other exception escapes either. Signatures are computed here
independently (RFC 2865 §3, RFC 3579 §3.2), and any one flipped bit in a
signed packet fails them. Inputs come from seeded generators, so a failure
names a reproducible case."""

import hashlib
import hmac
import random
import struct
from typing import Callable, List, Type

import pytest

from zephyrex.extensions.RADIUSWire import (
    HEADER_LENGTH,
    MAX_PACKET_LENGTH,
    MESSAGE_AUTHENTICATOR,
    MalformedPacket,
    message_authenticators,
    packet_header,
    raw_attributes,
    signed_by,
)
from zephyrex.extensions.radius_consumer.RADIUSClient import (
    DiscardedReply,
    build_access_request,
    verify_reply,
)
from zephyrex.extensions.radius_provider import RADIUSPackets as server_wire

SECRET = b"wire-fuzz-secret"
CASES = 3000
ZEROED_MESSAGE_AUTHENTICATOR = bytes([MESSAGE_AUTHENTICATOR, 18]) + bytes(16)


# ----- independent signing (no code under test) ------------------------------


def _attribute(kind: int, value: bytes) -> bytes:
    return bytes([kind, len(value) + 2]) + value


def _random_attributes(rng: random.Random, count: int) -> bytes:
    """Well-framed attributes of random types (never a Message-Authenticator)
    and values."""
    out = b""
    for _ in range(count):
        kind = rng.choice([k for k in range(1, 256) if k != MESSAGE_AUTHENTICATOR])
        out += _attribute(kind, rng.randbytes(rng.randrange(0, 40)))
    return out


def _signed_request(rng: random.Random, attributes: bytes) -> bytes:
    """An Access-Request carrying ``attributes`` after a Message-Authenticator
    that is the HMAC-MD5 of the packet with it zeroed."""
    body = ZEROED_MESSAGE_AUTHENTICATOR + attributes
    header = struct.pack("!BBH", 1, rng.randrange(256), HEADER_LENGTH + len(body))
    zeroed = header + rng.randbytes(16) + body
    signature = hmac.new(SECRET, zeroed, hashlib.md5).digest()
    return zeroed[: HEADER_LENGTH + 2] + signature + zeroed[HEADER_LENGTH + 18 :]


def _signed_reply(request_raw: bytes, code: int, attributes: bytes) -> bytes:
    """A reply to ``request_raw``: Message-Authenticator first, signed over
    the request's authenticator, then the Response Authenticator."""
    body = ZEROED_MESSAGE_AUTHENTICATOR + attributes
    header = struct.pack("!BBH", code, request_raw[1], HEADER_LENGTH + len(body))
    request_authenticator = request_raw[4:HEADER_LENGTH]
    signature = hmac.new(
        SECRET, header + request_authenticator + body, hashlib.md5
    ).digest()
    body = body[:2] + signature + body[18:]
    response = hashlib.md5(header + request_authenticator + body + SECRET).digest()
    return header + response + body


def _flips(packet: bytes) -> List[bytes]:
    """``packet`` with each one of its bits flipped."""
    return [
        packet[:i] + bytes([packet[i] ^ (1 << bit)]) + packet[i + 1 :]
        for i in range(len(packet))
        for bit in range(8)
    ]


def _datagrams(seed: int) -> List[bytes]:
    """Random datagrams, half of them with a plausible header."""
    rng = random.Random(seed)
    out: List[bytes] = []
    for n in range(CASES):
        size = rng.randrange(0, 120)
        datagram = rng.randbytes(size)
        if n % 2 and size >= 4:
            stated = rng.choice([size, size - 1, size + 1, HEADER_LENGTH, 0, 65535])
            datagram = datagram[:2] + struct.pack("!H", stated & 0xFFFF) + datagram[4:]
        out.append(datagram)
    return out


def _only(allowed: Type[BaseException], call: Callable[[], object]) -> None:
    try:
        call()
    except allowed:
        pass


# ----- the shared reading ----------------------------------------------------


def test_any_datagram_is_read_or_refused_as_malformed():
    for datagram in _datagrams(seed=2865):
        _only(MalformedPacket, lambda: raw_attributes(packet_header(datagram)[3]))


def test_the_header_cuts_padding_and_refuses_a_bad_length():
    packet = _signed_request(random.Random(1), b"")
    assert packet_header(packet + b"pad")[3] == packet
    for wrong in (b"", packet[: HEADER_LENGTH - 1], packet[:-1]):
        with pytest.raises(MalformedPacket):
            packet_header(wrong)
    too_long = packet[:2] + struct.pack("!H", MAX_PACKET_LENGTH + 1) + packet[4:]
    with pytest.raises(MalformedPacket):
        packet_header(too_long + bytes(MAX_PACKET_LENGTH))


def test_attribute_framing_is_checked():
    header = struct.pack("!BBH", 1, 0, 0) + bytes(16)
    for body in (b"\x01", b"\x01\x01", b"\x01\x05ab", b"\x01\x00"):
        with pytest.raises(MalformedPacket):
            raw_attributes(header + body)
    assert [(a.type, a.value) for a in raw_attributes(header + b"\x01\x04ab")] == [
        (1, b"ab")
    ]


def test_a_message_authenticator_of_the_wrong_length_never_verifies():
    packet = _signed_request(random.Random(2), _attribute(MESSAGE_AUTHENTICATOR, b""))
    found = message_authenticators(packet)
    assert len(found) == 2 and found[1].value == b""
    assert not signed_by(SECRET, packet, packet[4:HEADER_LENGTH], found[1])


# ----- the server's side -----------------------------------------------------


def test_a_signed_request_is_authentic_and_every_flipped_bit_is_not():
    packet = _signed_request(random.Random(3), _attribute(1, b"alice"))
    assert server_wire.request_is_authentic(packet, SECRET)
    assert not server_wire.request_is_authentic(packet, b"another-secret")
    for flipped in _flips(packet):
        try:
            assert not server_wire.request_is_authentic(flipped, SECRET)
        except MalformedPacket:
            pass


def test_any_datagram_s_authenticity_is_a_yes_no_or_malformed():
    for datagram in _datagrams(seed=3579):
        _only(
            MalformedPacket,
            lambda: server_wire.request_is_authentic(
                packet_header(datagram)[3], SECRET
            ),
        )


def test_an_authentic_request_with_any_attributes_reads_or_is_malformed():
    """A NAS holding the secret still never raises past MalformedPacket:
    pyrad's decoding and the User-Name and User-Password reads included."""
    rng = random.Random(5)
    for _ in range(CASES // 3):
        attributes = _random_attributes(rng, rng.randrange(0, 8))
        if rng.random() < 0.5:
            attributes += _attribute(1, rng.randbytes(rng.randrange(0, 20)))
        if rng.random() < 0.5:
            attributes += _attribute(2, rng.randbytes(rng.choice([0, 15, 16, 32, 129])))
        packet = _signed_request(rng, attributes)
        assert server_wire.request_is_authentic(packet, SECRET)

        def read() -> None:
            request = server_wire.decode_request(packet, SECRET)
            server_wire.raw_values(request, server_wire.EAP_MESSAGE)
            server_wire.user_name(request)
            server_wire.user_password(request)

        _only(MalformedPacket, read)


# ----- the client's side -----------------------------------------------------


def test_a_signed_reply_verifies_and_every_flipped_bit_is_discarded():
    request = build_access_request(SECRET, "alice", "wonderland")
    reply = _signed_reply(request.raw, 2, _attribute(18, b"welcome"))
    assert verify_reply(request, reply, SECRET).code == 2
    with pytest.raises(DiscardedReply):
        verify_reply(request, reply, b"another-secret")
    for flipped in _flips(reply):
        with pytest.raises(DiscardedReply):
            verify_reply(request, flipped, SECRET)


def test_any_datagram_answering_a_request_is_verified_or_discarded():
    request = build_access_request(SECRET, "alice", "wonderland")
    for datagram in _datagrams(seed=3596):
        if len(datagram) > 1:
            datagram = datagram[:1] + bytes([request.identifier]) + datagram[2:]
        with pytest.raises(DiscardedReply):
            verify_reply(request, datagram, SECRET)


def test_a_signed_reply_with_any_attributes_decodes_or_is_discarded():
    """A server holding the secret still never raises past DiscardedReply."""
    rng = random.Random(7)
    request = build_access_request(SECRET, "alice", "wonderland")
    for _ in range(CASES // 3):
        code = rng.choice([2, 3, 11])
        reply = _signed_reply(
            request.raw, code, _random_attributes(rng, rng.randrange(0, 8))
        )
        _only(DiscardedReply, lambda: verify_reply(request, reply, SECRET))

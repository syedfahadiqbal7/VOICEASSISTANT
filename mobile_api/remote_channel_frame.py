"""AES-256-GCM DataChannel framing with directional and replay protection.

Frames are transport primitives only. This module does not parse or dispatch
remote commands; callers must complete the signed ephemeral-key handshake
before constructing a codec with derived keys.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_PROTOCOL_VERSION = 1
_HEADER = struct.Struct("!BBQ")  # version, direction, uint64 sequence
_NONCE_PREFIX = b"VA1\x00"
_TAG_BYTES = 16
_MAX_SEQUENCE = (1 << 53) - 1  # Match the Dart/JSON safe-integer range
_DEFAULT_MAX_PLAINTEXT = 64 * 1024


class RemoteChannelFrameError(ValueError):
    """Malformed, unauthenticated, or replayed DataChannel frame."""


@dataclass(frozen=True)
class DecodedRemoteChannelFrame:
    direction: int
    sequence: int
    plaintext: bytes


class RemoteChannelFrameCodec:
    """One directional AES-GCM encoder/decoder; use a separate key per direction."""

    def __init__(self, *, key: bytes, direction: int,
                 max_plaintext_bytes: int = _DEFAULT_MAX_PLAINTEXT) -> None:
        if not isinstance(key, bytes) or len(key) != 32:
            raise RemoteChannelFrameError("AES-256-GCM key must be exactly 32 bytes")
        if type(direction) is not int or direction not in (0, 1):
            raise RemoteChannelFrameError("Frame direction is invalid")
        if (type(max_plaintext_bytes) is not int
                or not 1 <= max_plaintext_bytes <= _DEFAULT_MAX_PLAINTEXT):
            raise RemoteChannelFrameError("Frame size limit is invalid")
        self._aead = AESGCM(key)
        self.direction = direction
        self.max_plaintext_bytes = max_plaintext_bytes
        self._send_sequence = 0
        self._highest_received_sequence = 0

    def encode(self, plaintext: bytes) -> bytes:
        if not isinstance(plaintext, bytes) or not plaintext:
            raise RemoteChannelFrameError("Frame plaintext must be non-empty bytes")
        if len(plaintext) > self.max_plaintext_bytes:
            raise RemoteChannelFrameError("Frame plaintext exceeds its size limit")
        if self._send_sequence >= _MAX_SEQUENCE:
            raise RemoteChannelFrameError("Frame sequence space is exhausted")
        sequence = self._send_sequence + 1
        header = _HEADER.pack(_PROTOCOL_VERSION, self.direction, sequence)
        nonce = _NONCE_PREFIX + sequence.to_bytes(8, "big")
        encrypted = self._aead.encrypt(nonce, plaintext, header)
        self._send_sequence = sequence
        return header + encrypted

    def decode(self, frame: bytes) -> DecodedRemoteChannelFrame:
        if not isinstance(frame, bytes) or len(frame) < _HEADER.size + _TAG_BYTES + 1:
            raise RemoteChannelFrameError("DataChannel frame is truncated")
        if len(frame) > _HEADER.size + self.max_plaintext_bytes + _TAG_BYTES:
            raise RemoteChannelFrameError("DataChannel frame exceeds its size limit")
        header = frame[:_HEADER.size]
        version, direction, sequence = _HEADER.unpack(header)
        if version != _PROTOCOL_VERSION:
            raise RemoteChannelFrameError("DataChannel protocol version is unsupported")
        if direction != self.direction:
            raise RemoteChannelFrameError("DataChannel frame direction is invalid")
        if sequence == 0 or sequence <= self._highest_received_sequence:
            raise RemoteChannelFrameError("DataChannel frame is replayed or out of order")
        nonce = _NONCE_PREFIX + sequence.to_bytes(8, "big")
        try:
            plaintext = self._aead.decrypt(nonce, frame[_HEADER.size:], header)
        except (InvalidTag, ValueError) as error:
            raise RemoteChannelFrameError("DataChannel frame authentication failed") from error
        if not plaintext or len(plaintext) > self.max_plaintext_bytes:
            raise RemoteChannelFrameError("DataChannel plaintext is invalid")
        # Commit replay state only after successful authentication.
        self._highest_received_sequence = sequence
        return DecodedRemoteChannelFrame(direction, sequence, plaintext)

"""Ephemeral X25519 + HKDF key schedule for remote DataChannel sessions.

This module deliberately exposes primitives only. It does not activate
application framing or command dispatch; callers must authenticate and sign
the complete handshake transcript against the pinned desktop/mobile keys.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_PROTOCOL_VERSION = 1
_DOMAIN_SALT = b"VOICEASSISTANT-REMOTE-CHANNEL-v1\x00"
_HKDF_INFO = b"VOICEASSISTANT-REMOTE-CHANNEL-KEYS-v1"
_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class RemoteChannelCryptoError(ValueError):
    """Invalid remote-channel key material or context."""


@dataclass(frozen=True)
class RemoteChannelKeyPair:
    """Ephemeral X25519 key pair; private material stays in the key object."""

    private_key: X25519PrivateKey
    public_key: bytes


@dataclass(frozen=True)
class RemoteChannelKeys:
    """Directional 256-bit keys; initiator is the mobile offerer."""

    mobile_to_desktop: bytes
    desktop_to_mobile: bytes


def generate_ephemeral_key_pair() -> RemoteChannelKeyPair:
    private_key = X25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return RemoteChannelKeyPair(private_key=private_key, public_key=public_key)


def ephemeral_key_pair_from_private_bytes(private_bytes: bytes) -> RemoteChannelKeyPair:
    """Deterministic constructor used by interoperability tests only."""
    if not isinstance(private_bytes, bytes) or len(private_bytes) != 32:
        raise RemoteChannelCryptoError("X25519 private key must be exactly 32 bytes")
    private_key = X25519PrivateKey.from_private_bytes(private_bytes)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return RemoteChannelKeyPair(private_key=private_key, public_key=public_key)


def _context_bytes(*, session_id: str, mobile_device_id: str,
                   desktop_identity_id: str) -> bytes:
    values = {
        "session_id": session_id,
        "mobile_device_id": mobile_device_id,
        "desktop_identity_id": desktop_identity_id,
    }
    if any(not isinstance(value, str) or not _ID_PATTERN.fullmatch(value)
           for value in values.values()):
        raise RemoteChannelCryptoError("Remote-channel context identifiers are invalid")
    context = {
        "desktop_identity_id": desktop_identity_id,
        "mobile_device_id": mobile_device_id,
        "protocol_version": _PROTOCOL_VERSION,
        "session_id": session_id,
    }
    return json.dumps(
        context, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def derive_remote_channel_keys(
    *, local_private_key: X25519PrivateKey, remote_public_key: bytes,
    session_id: str, mobile_device_id: str, desktop_identity_id: str,
) -> RemoteChannelKeys:
    """Derive identical, role-separated keys from an authenticated X25519 exchange.

    The returned values are not authentication proofs. Both peers must sign
    and verify the handshake transcript using their already-pinned Ed25519
    identities before accepting or using these keys.
    """
    if not isinstance(remote_public_key, bytes) or len(remote_public_key) != 32:
        raise RemoteChannelCryptoError("X25519 public key must be exactly 32 bytes")
    context = _context_bytes(
        session_id=session_id,
        mobile_device_id=mobile_device_id,
        desktop_identity_id=desktop_identity_id,
    )
    try:
        remote = X25519PublicKey.from_public_bytes(remote_public_key)
        shared_secret = local_private_key.exchange(remote)
    except (TypeError, ValueError) as error:
        raise RemoteChannelCryptoError("X25519 key agreement failed") from error
    salt = hashlib.sha256(_DOMAIN_SALT + context).digest()
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=salt,
        info=_HKDF_INFO,
    ).derive(shared_secret)
    return RemoteChannelKeys(
        mobile_to_desktop=material[:32],
        desktop_to_mobile=material[32:],
    )

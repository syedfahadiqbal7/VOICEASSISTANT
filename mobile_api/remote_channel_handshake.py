"""Mutually authenticated ephemeral handshake for the remote DataChannel.

The handshake authenticates X25519 ephemeral keys with the already-paired
Ed25519 identities. It is deliberately independent from command dispatch.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from mobile_api.remote_channel_crypto import (
    RemoteChannelCryptoError,
    derive_remote_channel_keys,
    generate_ephemeral_key_pair,
)
from mobile_api.signaling import canonical_json

_PROTOCOL_VERSION = 1
_MAX_MESSAGE_BYTES = 4096
_MAX_CLOCK_SKEW_MS = 10_000
_HANDSHAKE_TTL_MS = 60_000
_MAX_REPLAY_ENTRIES = 20_000
_ID = re.compile(r"^[0-9a-f]{32}$")
_DOMAIN_CLIENT = b"VOICEASSISTANT-REMOTE-CHANNEL-CLIENT-HELLO-v1\x00"
_DOMAIN_SERVER = b"VOICEASSISTANT-REMOTE-CHANNEL-SERVER-HELLO-v1\x00"


class RemoteChannelHandshakeError(ValueError):
    """Invalid or unauthenticated remote-channel handshake."""


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value, *, expected_length: int) -> bytes:
    if not isinstance(value, str) or not value or len(value) > 128 or "=" in value:
        raise RemoteChannelHandshakeError("Handshake base64url field is malformed")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error) as error:
        raise RemoteChannelHandshakeError("Handshake base64url field is malformed") from error
    if len(decoded) != expected_length or _b64encode(decoded) != value:
        raise RemoteChannelHandshakeError("Handshake base64url field has an invalid length or encoding")
    return decoded


def _validate_context(message: dict, *, session_id: str, device_id: str,
                      desktop_identity_id: str) -> None:
    if (
        type(message.get("protocol_version")) is not int or message.get("protocol_version") != _PROTOCOL_VERSION
        or message.get("session_id") != session_id
        or message.get("mobile_device_id") != device_id
        or message.get("desktop_identity_id") != desktop_identity_id
        or any(not isinstance(value, str) or not _ID.fullmatch(value)
               for value in (session_id, device_id, desktop_identity_id))
    ):
        raise RemoteChannelHandshakeError("Handshake identity or session context does not match")


def _validate_time(value, now_ms: int) -> None:
    if type(value) is not int or value < 0:
        raise RemoteChannelHandshakeError("Handshake timestamp is invalid")
    if value > now_ms + _MAX_CLOCK_SKEW_MS or value < now_ms - _HANDSHAKE_TTL_MS - _MAX_CLOCK_SKEW_MS:
        raise RemoteChannelHandshakeError("Handshake is expired or issued in the future")


class HandshakeReplayGuard:
    """Bounded, thread-safe replay cache; entries expire with handshake TTL."""

    def __init__(self, max_entries: int = _MAX_REPLAY_ENTRIES):
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str, str], int] = OrderedDict()
        self._lock = threading.Lock()

    def accept(self, *, session_id: str, device_id: str, handshake_id: str,
               expires_at_ms: int, now_ms: int) -> None:
        key = (session_id, device_id, handshake_id)
        with self._lock:
            expired = [item for item, expiry in self._entries.items() if expiry <= now_ms]
            for item in expired:
                self._entries.pop(item, None)
            if key in self._entries:
                raise RemoteChannelHandshakeError("Handshake replay was detected")
            if len(self._entries) >= self._max_entries:
                raise RemoteChannelHandshakeError("Handshake replay cache is full")
            self._entries[key] = expires_at_ms


# All desktop peers in this process share one replay namespace. Creating a
# guard per peer would allow the same signed hello to be replayed on a new peer.
_PROCESS_HANDSHAKE_REPLAY_GUARD = HandshakeReplayGuard()


@dataclass(frozen=True)
class DesktopHandshakeResult:
    response: dict
    mobile_to_desktop_key: bytes
    desktop_to_mobile_key: bytes
    handshake_id: str


class DesktopRemoteChannelHandshake:
    def __init__(self, *, session_id: str, device_id: str,
                 identity_store, device_registry,
                 replay_guard: HandshakeReplayGuard | None = None,
                 now_ms: int | None = None):
        self.session_id = session_id
        self.device_id = device_id
        self.identity_store = identity_store
        self.device_registry = device_registry
        self.replay_guard = replay_guard or _PROCESS_HANDSHAKE_REPLAY_GUARD
        self.now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        self._completed = False

    def accept_client_hello(self, message: dict) -> DesktopHandshakeResult:
        if self._completed:
            raise RemoteChannelHandshakeError("Only one handshake is accepted per DataChannel")
        expected = {
            "protocol_version", "message_type", "session_id", "mobile_device_id",
            "desktop_identity_id", "handshake_id", "issued_at_ms",
            "mobile_ephemeral_public_key", "signature",
        }
        if not isinstance(message, dict) or set(message) != expected:
            raise RemoteChannelHandshakeError("Client handshake message has an invalid shape")
        if len(canonical_json(message)) > _MAX_MESSAGE_BYTES:
            raise RemoteChannelHandshakeError("Client handshake message exceeds its size limit")
        desktop = self.identity_store.status()
        if not desktop.get("initialized"):
            raise RemoteChannelHandshakeError("Desktop signing identity is unavailable")
        _validate_context(
            message, session_id=self.session_id, device_id=self.device_id,
            desktop_identity_id=desktop["identity_id"],
        )
        if message["message_type"] != "client_hello" or not isinstance(message["handshake_id"], str) or not _ID.fullmatch(message["handshake_id"]):
            raise RemoteChannelHandshakeError("Client handshake type or identifier is invalid")
        _validate_time(message["issued_at_ms"], self.now_ms)
        mobile_identity = self.device_registry.get_device_identity(self.device_id)
        if mobile_identity is None:
            raise RemoteChannelHandshakeError("Mobile identity is unknown, unpaired, or revoked")
        mobile_public = _b64decode(mobile_identity["public_key"], expected_length=32)
        mobile_ephemeral = _b64decode(message["mobile_ephemeral_public_key"], expected_length=32)
        signature = _b64decode(message["signature"], expected_length=64)
        unsigned = {key: value for key, value in message.items() if key != "signature"}
        try:
            Ed25519PublicKey.from_public_bytes(mobile_public).verify(
                signature, _DOMAIN_CLIENT + canonical_json(unsigned),
            )
        except (InvalidSignature, ValueError) as error:
            raise RemoteChannelHandshakeError("Client handshake signature verification failed") from error

        self.replay_guard.accept(
            session_id=self.session_id, device_id=self.device_id,
            handshake_id=message["handshake_id"],
            expires_at_ms=message["issued_at_ms"] + _HANDSHAKE_TTL_MS,
            now_ms=self.now_ms,
        )
        ephemeral = generate_ephemeral_key_pair()
        transcript = {
            "protocol_version": _PROTOCOL_VERSION,
            "message_type": "server_hello",
            "session_id": self.session_id,
            "mobile_device_id": self.device_id,
            "desktop_identity_id": desktop["identity_id"],
            "handshake_id": message["handshake_id"],
            "issued_at_ms": message["issued_at_ms"],
            "mobile_ephemeral_public_key": message["mobile_ephemeral_public_key"],
            "desktop_ephemeral_public_key": _b64encode(ephemeral.public_key),
            "mobile_signature": message["signature"],
        }
        server_signature = self.identity_store.sign(
            _DOMAIN_SERVER + canonical_json(transcript),
        )
        response = {**transcript, "signature": _b64encode(server_signature)}
        try:
            keys = derive_remote_channel_keys(
                local_private_key=ephemeral.private_key,
                remote_public_key=mobile_ephemeral,
                session_id=self.session_id,
                mobile_device_id=self.device_id,
                desktop_identity_id=desktop["identity_id"],
            )
        except RemoteChannelCryptoError as error:
            raise RemoteChannelHandshakeError("Ephemeral key agreement failed") from error
        self._completed = True
        return DesktopHandshakeResult(
            response=response,
            mobile_to_desktop_key=keys.mobile_to_desktop,
            desktop_to_mobile_key=keys.desktop_to_mobile,
            handshake_id=message["handshake_id"],
        )

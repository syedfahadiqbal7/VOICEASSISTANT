"""End-to-end signed signaling transport over an authenticated relay socket.

The relay is treated as an untrusted byte-forwarder. This layer verifies the
peer identity, session binding, expiry and replay sequence before delivering
an envelope to a WebRTC signaling consumer. It never handles commands.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from mobile_api.signaling import (
    MAX_ENVELOPE_BYTES,
    ReplayGuard,
    SignalingEnvelopeError,
    create_signed_envelope,
    verify_mobile_signaling_envelope,
)

_ALLOWED_MESSAGE_TYPES = frozenset({
    "sdp.offer", "sdp.answer", "ice.candidate", "ice.complete",
})


class RelaySignalingTransportError(ValueError):
    """A relay signaling frame failed validation."""


class DesktopRelaySignalingTransport:
    """Desktop-side signed envelope sender/receiver for one live relay session.

    `send_text` must be the authenticated WebSocket's send operation.
    `device_registry` is the existing enrolled-device registry; keys are
    resolved there, never from relay-provided envelope fields.
    """

    def __init__(
        self, *, identity_store: Any, device_registry: Any,
        desktop_id: str, mobile_id: str, expected_mobile_public_key: str,
        session_id: str, send_text: Callable[[str], None],
        replay_guard: ReplayGuard | None = None,
    ) -> None:
        self._identity = identity_store
        self._registry = device_registry
        self._desktop_id = desktop_id
        self._mobile_id = mobile_id
        self._expected_mobile_public_key = expected_mobile_public_key
        self._session_id = session_id
        self._send_text = send_text
        self._replay = replay_guard or ReplayGuard()
        self._sequence = 0

        status = identity_store.status()
        if (
            not isinstance(status, dict) or status.get("initialized") is not True
            or status.get("identity_id") != desktop_id
            or status.get("algorithm") != "Ed25519"
        ):
            raise RelaySignalingTransportError("Desktop identity is not initialized for this relay session")
        enrolled = device_registry.get_device_identity(mobile_id)
        if (
            not isinstance(enrolled, dict)
            or enrolled.get("device_id") != mobile_id
            or enrolled.get("algorithm") != "Ed25519"
            or enrolled.get("public_key") != expected_mobile_public_key
        ):
            raise RelaySignalingTransportError(
                "Mobile device is not actively enrolled with the key bound by this grant"
            )

    def send(self, message_type: str, payload: dict[str, Any], *, ttl_ms: int = 30_000) -> dict[str, Any]:
        if message_type not in _ALLOWED_MESSAGE_TYPES:
            raise RelaySignalingTransportError("Unsupported relay signaling message type")
        self._sequence += 1
        try:
            envelope = create_signed_envelope(
                sender_id=self._desktop_id,
                recipient_id=self._mobile_id,
                session_id=self._session_id,
                sequence=self._sequence,
                message_type=message_type,
                payload=payload,
                sign=self._identity.sign,
                ttl_ms=ttl_ms,
            )
            wire = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if len(wire.encode("utf-8")) > MAX_ENVELOPE_BYTES:
                raise RelaySignalingTransportError("Relay signaling frame exceeds its byte limit")
            self._send_text(wire)
            return envelope
        except SignalingEnvelopeError as error:
            raise RelaySignalingTransportError(str(error)) from error

    def receive(self, raw_frame: str) -> dict[str, Any]:
        if not isinstance(raw_frame, str) or len(raw_frame.encode("utf-8")) > MAX_ENVELOPE_BYTES:
            raise RelaySignalingTransportError("Relay signaling frame is invalid or oversized")
        try:
            envelope = json.loads(raw_frame)
        except (ValueError, TypeError) as error:
            raise RelaySignalingTransportError("Relay signaling frame is not valid JSON") from error
        if not isinstance(envelope, dict) or envelope.get("message_type") not in _ALLOWED_MESSAGE_TYPES:
            raise RelaySignalingTransportError("Relay frame is not an allowed signaling envelope")
        # The enrollment must remain active and retain the exact key pinned
        # by the desktop-signed QR grant for the entire relay session.
        enrolled = self._registry.get_device_identity(self._mobile_id)
        if (
            not isinstance(enrolled, dict)
            or enrolled.get("device_id") != self._mobile_id
            or enrolled.get("algorithm") != "Ed25519"
            or enrolled.get("public_key") != self._expected_mobile_public_key
        ):
            raise RelaySignalingTransportError(
                "Mobile enrollment or public key changed during the relay session"
            )
        try:
            return verify_mobile_signaling_envelope(
                envelope,
                registry=self._registry,
                expected_recipient_id=self._desktop_id,
                expected_session_id=self._session_id,
                replay_guard=self._replay,
            )
        except SignalingEnvelopeError as error:
            raise RelaySignalingTransportError(str(error)) from error

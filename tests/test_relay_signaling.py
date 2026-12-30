"""Tests for desktop end-to-end signed signaling over the relay."""
from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mobile_api.relay_signaling import (
    DesktopRelaySignalingTransport,
    RelaySignalingTransportError,
)
from mobile_api.signaling import create_signed_envelope


def _b64(value: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


class Identity:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.public_key = _b64(public)
        self.identity_id = "a" * 32

    def status(self):
        return {
            "initialized": True, "algorithm": "Ed25519",
            "identity_id": self.identity_id, "public_key": self.public_key,
        }

    def sign(self, message: bytes) -> bytes:
        return self.key.sign(message)


class Registry:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.public_key = _b64(public)
        self.device_id = "b" * 32

    def get_device_identity(self, device_id):
        if device_id != self.device_id:
            return None
        return {
            "device_id": self.device_id,
            "algorithm": "Ed25519",
            "public_key": self.public_key,
        }

    def sign(self, message: bytes) -> bytes:
        return self.key.sign(message)


def _transport():
    identity = Identity()
    registry = Registry()
    sent = []
    transport = DesktopRelaySignalingTransport(
        identity_store=identity,
        device_registry=registry,
        desktop_id=identity.identity_id,
        mobile_id=registry.device_id,
        expected_mobile_public_key=registry.public_key,
        session_id="c" * 32,
        send_text=sent.append,
    )
    return identity, registry, sent, transport


def test_desktop_sends_signed_envelope_with_bound_peer_and_session():
    identity, registry, sent, transport = _transport()
    envelope = transport.send("sdp.offer", {"sdp": "v=0"})
    assert len(sent) == 1
    assert json.loads(sent[0]) == envelope
    assert envelope["sender_id"] == identity.identity_id
    assert envelope["recipient_id"] == registry.device_id
    assert envelope["session_id"] == "c" * 32
    assert envelope["sequence"] == 1
    assert len(envelope["signature"]) == 86


def test_desktop_rejects_registry_key_rotation_during_active_session():
    identity, registry, _sent, transport = _transport()
    envelope = create_signed_envelope(
        sender_id=registry.device_id,
        recipient_id=identity.identity_id,
        session_id="c" * 32,
        sequence=1,
        message_type="sdp.offer",
        payload={"sdp": "v=0"},
        sign=registry.sign,
    )
    replacement = Ed25519PrivateKey.generate().public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    registry.public_key = _b64(replacement)
    with pytest.raises(RelaySignalingTransportError, match="changed during"):
        transport.receive(json.dumps(envelope))


def test_desktop_rejects_registry_key_changed_after_grant_creation():
    identity = Identity()
    registry = Registry()
    with pytest.raises(RelaySignalingTransportError, match="key bound by this grant"):
        DesktopRelaySignalingTransport(
            identity_store=identity,
            device_registry=registry,
            desktop_id=identity.identity_id,
            mobile_id=registry.device_id,
            expected_mobile_public_key="Z" * 43,
            session_id="c" * 32,
            send_text=lambda _value: None,
        )


def test_desktop_rejects_non_signaling_message_type():
    _identity, _registry, _sent, transport = _transport()
    with pytest.raises(RelaySignalingTransportError, match="Unsupported"):
        transport.send("remote.command", {"command": "run"})


def test_desktop_verifies_mobile_signature_and_delivers_verified_envelope():
    identity, registry, _sent, transport = _transport()
    envelope = create_signed_envelope(
        sender_id=registry.device_id,
        recipient_id=identity.identity_id,
        session_id="c" * 32,
        sequence=1,
        message_type="ice.candidate",
        payload={"candidate": "candidate:1"},
        sign=registry.sign,
    )
    verified = transport.receive(json.dumps(envelope))
    assert verified["message_type"] == "ice.candidate"
    assert verified["payload"] == {"candidate": "candidate:1"}
    assert "signature" not in verified


def test_desktop_rejects_tampering_wrong_recipient_and_replay():
    identity, registry, _sent, transport = _transport()
    envelope = create_signed_envelope(
        sender_id=registry.device_id,
        recipient_id=identity.identity_id,
        session_id="c" * 32,
        sequence=1,
        message_type="sdp.answer",
        payload={"sdp": "v=0"},
        sign=registry.sign,
    )
    tampered = dict(envelope)
    tampered["payload"] = {"sdp": "attacker"}
    with pytest.raises(RelaySignalingTransportError):
        transport.receive(json.dumps(tampered))

    wrong_recipient = create_signed_envelope(
        sender_id=registry.device_id,
        recipient_id="d" * 32,
        session_id="c" * 32,
        sequence=1,
        message_type="sdp.answer",
        payload={"sdp": "v=0"},
        sign=registry.sign,
    )
    with pytest.raises(RelaySignalingTransportError, match="recipient"):
        transport.receive(json.dumps(wrong_recipient))

    assert transport.receive(json.dumps(envelope))["sequence"] == 1
    with pytest.raises(RelaySignalingTransportError, match="Replayed"):
        transport.receive(json.dumps(envelope))


def test_desktop_rejects_unknown_mobile_and_oversized_or_malformed_frames():
    identity = Identity()
    registry = Registry()
    with pytest.raises(RelaySignalingTransportError, match="not actively enrolled"):
        DesktopRelaySignalingTransport(
            identity_store=identity,
            device_registry=registry,
            desktop_id=identity.identity_id,
            mobile_id="d" * 32,
            expected_mobile_public_key=registry.public_key,
            session_id="c" * 32,
            send_text=lambda _value: None,
        )

    _identity, _registry, _sent, transport = _transport()
    with pytest.raises(RelaySignalingTransportError, match="oversized"):
        transport.receive(" " * (64 * 1024 + 1))
    with pytest.raises(RelaySignalingTransportError, match="JSON"):
        transport.receive("not-json")

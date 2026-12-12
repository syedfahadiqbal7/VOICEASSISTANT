from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.remote_identity import RemoteIdentityStore
from mobile_api.remote_channel_handshake import (
    DesktopRemoteChannelHandshake,
    HandshakeReplayGuard,
    RemoteChannelHandshakeError,
)
from mobile_api.signaling import canonical_json

_CLIENT_DOMAIN = b"VOICEASSISTANT-REMOTE-CHANNEL-CLIENT-HELLO-v1\x00"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


class _Registry:
    def __init__(self, public_key: str | None):
        self.public_key = public_key

    def get_device_identity(self, device_id: str):
        if self.public_key is None:
            return None
        return {"device_id": device_id, "public_key": self.public_key}


def _client_hello(private_key, *, now_ms=1_800_000_000_000):
    public = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    unsigned = {
        "protocol_version": 1,
        "message_type": "client_hello",
        "session_id": "b" * 32,
        "mobile_device_id": "a" * 32,
        "desktop_identity_id": "d" * 32,
        "handshake_id": "c" * 32,
        "issued_at_ms": now_ms,
        "mobile_ephemeral_public_key": _b64(ephemeral_public),
    }
    message = {
        **unsigned,
        "signature": _b64(private_key.sign(_CLIENT_DOMAIN + canonical_json(unsigned))),
    }
    return message, ephemeral


def test_desktop_handshake_authenticates_both_identities_and_derives_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    desktop_identity = RemoteIdentityStore(tmp_path / "desktop.json")
    desktop_identity.bootstrap(confirmed=True)
    desktop_id = desktop_identity.status()["identity_id"]
    mobile_private = Ed25519PrivateKey.generate()
    mobile_public = mobile_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    message, mobile_ephemeral = _client_hello(mobile_private)
    message["desktop_identity_id"] = desktop_id
    unsigned = {key: value for key, value in message.items() if key != "signature"}
    message["signature"] = _b64(mobile_private.sign(_CLIENT_DOMAIN + canonical_json(unsigned)))
    now = message["issued_at_ms"]
    handshake = DesktopRemoteChannelHandshake(
        session_id="b" * 32,
        device_id="a" * 32,
        identity_store=desktop_identity,
        device_registry=_Registry(_b64(mobile_public)),
        replay_guard=HandshakeReplayGuard(),
        now_ms=now,
    )
    result = handshake.accept_client_hello(message)
    assert result.response["message_type"] == "server_hello"
    assert result.response["handshake_id"] == message["handshake_id"]
    assert result.response["mobile_signature"] == message["signature"]
    assert len(result.mobile_to_desktop_key) == 32
    assert len(result.desktop_to_mobile_key) == 32
    assert result.mobile_to_desktop_key != result.desktop_to_mobile_key

    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    remote = X25519PublicKey.from_public_bytes(
        base64.urlsafe_b64decode(message["mobile_ephemeral_public_key"] + "=" * (-len(message["mobile_ephemeral_public_key"]) % 4))
    )
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes
    # Independently derive the same keys using the client's ephemeral private key.
    from mobile_api.remote_channel_crypto import derive_remote_channel_keys
    mobile_keys = derive_remote_channel_keys(
        local_private_key=mobile_ephemeral,
        remote_public_key=base64.urlsafe_b64decode(
            result.response["desktop_ephemeral_public_key"] + "=" * (-len(result.response["desktop_ephemeral_public_key"]) % 4)
        ),
        session_id="b" * 32,
        mobile_device_id="a" * 32,
        desktop_identity_id=desktop_id,
    )
    assert result.mobile_to_desktop_key == mobile_keys.mobile_to_desktop
    assert result.desktop_to_mobile_key == mobile_keys.desktop_to_mobile


def test_desktop_handshake_rejects_tampering_context_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    desktop = RemoteIdentityStore(tmp_path / "desktop.json")
    desktop.bootstrap(confirmed=True)
    desktop_id = desktop.status()["identity_id"]
    mobile = Ed25519PrivateKey.generate()
    mobile_public = mobile.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    message, _ = _client_hello(mobile)
    message["desktop_identity_id"] = desktop_id
    unsigned = {key: value for key, value in message.items() if key != "signature"}
    message["signature"] = _b64(mobile.sign(_CLIENT_DOMAIN + canonical_json(unsigned)))
    guard = HandshakeReplayGuard()

    def create():
        return DesktopRemoteChannelHandshake(
            session_id="b" * 32,
            device_id="a" * 32,
            identity_store=desktop,
            device_registry=_Registry(_b64(mobile_public)),
            replay_guard=guard,
            now_ms=message["issued_at_ms"],
        )

    tampered = dict(message)
    tampered["mobile_ephemeral_public_key"] = _b64(bytes(32))
    with pytest.raises(RemoteChannelHandshakeError, match="signature"):
        create().accept_client_hello(tampered)

    wrong_context = dict(message)
    wrong_context["session_id"] = "e" * 32
    with pytest.raises(RemoteChannelHandshakeError, match="context"):
        create().accept_client_hello(wrong_context)

    create().accept_client_hello(message)
    with pytest.raises(RemoteChannelHandshakeError, match="replay"):
        create().accept_client_hello(message)


def test_desktop_handshake_rejects_unpaired_and_expired_mobile_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    desktop = RemoteIdentityStore(tmp_path / "desktop.json")
    desktop.bootstrap(confirmed=True)
    mobile = Ed25519PrivateKey.generate()
    message, _ = _client_hello(mobile)
    message["desktop_identity_id"] = desktop.status()["identity_id"]
    unsigned = {key: value for key, value in message.items() if key != "signature"}
    message["signature"] = _b64(mobile.sign(_CLIENT_DOMAIN + canonical_json(unsigned)))
    base = dict(
        session_id="b" * 32,
        device_id="a" * 32,
        identity_store=desktop,
        replay_guard=HandshakeReplayGuard(),
    )
    with pytest.raises(RemoteChannelHandshakeError, match="unknown"):
        DesktopRemoteChannelHandshake(
            **base, device_registry=_Registry(None),
            now_ms=message["issued_at_ms"],
        ).accept_client_hello(message)
    with pytest.raises(RemoteChannelHandshakeError, match="expired"):
        DesktopRemoteChannelHandshake(
            **base,
            device_registry=_Registry(_b64(mobile.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            ))),
            now_ms=message["issued_at_ms"] + 120_001,
        ).accept_client_hello(message)

def test_default_replay_guard_is_shared_across_desktop_peer_instances(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    desktop = RemoteIdentityStore(tmp_path / "desktop.json")
    desktop.bootstrap(confirmed=True)
    mobile = Ed25519PrivateKey.generate()
    mobile_public = mobile.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    message, _ = _client_hello(mobile)
    message["desktop_identity_id"] = desktop.status()["identity_id"]
    unsigned = {key: value for key, value in message.items() if key != "signature"}
    message["signature"] = _b64(mobile.sign(_CLIENT_DOMAIN + canonical_json(unsigned)))

    def create_peer():
        return DesktopRemoteChannelHandshake(
            session_id="b" * 32,
            device_id="a" * 32,
            identity_store=desktop,
            device_registry=_Registry(_b64(mobile_public)),
            now_ms=message["issued_at_ms"],
        )

    create_peer().accept_client_hello(message)
    with pytest.raises(RemoteChannelHandshakeError, match="replay"):
        create_peer().accept_client_hello(message)


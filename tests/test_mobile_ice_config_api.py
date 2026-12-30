from __future__ import annotations

import base64
import hashlib
import hmac
import time

from fastapi.testclient import TestClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import mobile_api.server as server
from mobile_api.device_registry import MobileDeviceRegistry
from mobile_api.rate_limiter import DeviceRateLimiter
from mobile_api.remote_sessions import RemoteSessionStore
from mobile_api.signaling import canonical_json


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _active_remote_session(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "8b" * 32)
    registry = MobileDeviceRegistry(tmp_path / "ice_devices.json")
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    device = registry.register("ICE config test phone", public_key_ed25519=_b64(public))
    sessions = RemoteSessionStore()
    now_ms = int(time.time() * 1000)
    challenge = sessions.create_challenge(device["device_id"], registry, now_ms=now_ms)
    proof = {
        "protocol_version": 1,
        "session_id": challenge["session_id"],
        "device_id": device["device_id"],
        "challenge": challenge["challenge"],
        "issued_at_ms": now_ms,
    }
    ticket = sessions.complete_challenge(
        session_id=challenge["session_id"],
        device_id=device["device_id"],
        challenge=challenge["challenge"],
        issued_at_ms=now_ms,
        signature=_b64(private.sign(canonical_json(proof))),
        registry=registry,
        now_ms=now_ms + 1,
    )
    monkeypatch.setattr(server, "mobile_devices", registry)
    monkeypatch.setattr(server, "remote_session_store", sessions)
    monkeypatch.setattr(server, "mobile_rate_limiter", DeviceRateLimiter())
    headers = {
        "x-voiceassistant-session-id": ticket["session_id"],
        "x-voiceassistant-session-ticket": ticket["access_ticket"],
        "x-voiceassistant-device-id": device["device_id"],
    }
    return registry, device, sessions, headers


def test_remote_ice_endpoint_returns_device_bound_short_lived_turn_credentials(tmp_path, monkeypatch):
    _registry, device, _sessions, headers = _active_remote_session(tmp_path, monkeypatch)
    secret = "turn-shared-secret-" + ("x" * 40)
    monkeypatch.setenv("VOICEASSISTANT_STUN_URLS", "stun:stun.example.test:3478")
    monkeypatch.setenv("VOICEASSISTANT_TURN_URLS", "turn:turn.example.test:3478?transport=udp")
    monkeypatch.setenv("VOICEASSISTANT_TURN_SHARED_SECRET", secret)
    monkeypatch.setenv("VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS", "300")

    response = TestClient(server.app, base_url="https://testserver").get(
        "/remote/ice-servers", headers=headers,
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["pragma"] == "no-cache"
    payload = response.json()
    assert payload["ice_servers"][0]["urls"] == ["stun:stun.example.test:3478"]
    turn = payload["ice_servers"][1]
    assert turn["username"].endswith(":" + device["device_id"])
    expected = base64.b64encode(
        hmac.new(secret.encode(), turn["username"].encode(), hashlib.sha1).digest()
    ).decode()
    assert turn["credential"] == expected
    assert payload["credential_ttl_seconds"] == 300
    assert secret not in response.text


def test_remote_ice_endpoint_rejects_missing_or_revoked_session(tmp_path, monkeypatch):
    registry, device, _sessions, headers = _active_remote_session(tmp_path, monkeypatch)
    monkeypatch.setenv("VOICEASSISTANT_STUN_URLS", "stun:stun.example.test:3478")
    client = TestClient(server.app, base_url="https://testserver")
    assert client.get("/remote/ice-servers").status_code == 401
    registry.revoke(device["device_id"])
    assert client.get("/remote/ice-servers", headers=headers).status_code == 401


def test_remote_ice_endpoint_requires_https_and_rate_limits(tmp_path, monkeypatch):
    _registry, _device, _sessions, headers = _active_remote_session(tmp_path, monkeypatch)
    monkeypatch.setenv("VOICEASSISTANT_STUN_URLS", "stun:stun.example.test:3478")
    insecure = TestClient(server.app, base_url="http://testserver")
    assert insecure.get("/remote/ice-servers", headers=headers).status_code == 400

    monkeypatch.setattr(server, "mobile_rate_limiter", DeviceRateLimiter(max_messages=1, max_user_messages=1))
    secure = TestClient(server.app, base_url="https://testserver")
    assert secure.get("/remote/ice-servers", headers=headers).status_code == 200
    assert secure.get("/remote/ice-servers", headers=headers).status_code == 429

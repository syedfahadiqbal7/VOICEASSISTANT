from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from mobile_api.ice_config import IceConfigurationError, build_ice_server_config


DEVICE = "a" * 32
NOW = 1_800_000_000


def test_builds_stun_and_coturn_rest_credentials_without_exposing_secret():
    secret = "s" * 48
    config = build_ice_server_config(
        DEVICE,
        environ={
            "VOICEASSISTANT_STUN_URLS": "stun:stun.example.test:3478",
            "VOICEASSISTANT_TURN_URLS": "turn:turn.example.test:3478?transport=udp,turns:turn.example.test:5349",
            "VOICEASSISTANT_TURN_SHARED_SECRET": secret,
            "VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS": "600",
        },
        now_seconds=NOW,
    )
    assert config["expires_at_ms"] == (NOW + 600) * 1000
    assert config["credential_ttl_seconds"] == 600
    assert config["ice_servers"][0] == {"urls": ["stun:stun.example.test:3478"]}
    turn = config["ice_servers"][1]
    assert turn["urls"] == [
        "turn:turn.example.test:3478?transport=udp",
        "turns:turn.example.test:5349",
    ]
    assert turn["username"] == f"{NOW + 600}:{DEVICE}"
    expected = base64.b64encode(
        hmac.new(secret.encode(), turn["username"].encode(), hashlib.sha1).digest()
    ).decode()
    assert turn["credential"] == expected
    assert secret not in repr(config)


def test_stun_only_does_not_require_turn_secret():
    config = build_ice_server_config(
        DEVICE,
        environ={"VOICEASSISTANT_STUN_URLS": "stun:stun.example.test:19302"},
        now_seconds=NOW,
    )
    assert len(config["ice_servers"]) == 1
    assert "username" not in config["ice_servers"][0]


@pytest.mark.parametrize("urls", [
    "http://turn.example.test",
    "turn://user:password@turn.example.test",
    "turn:user:password@turn.example.test:3478",
    "turn:turn.example.test#fragment",
    "turn:turn.example.test?transport=udp&secret=x",
    "turn:turn.example.test:99999",
    "turn:[2001:db8::1",
])
def test_rejects_unsafe_turn_urls(urls):
    with pytest.raises(IceConfigurationError):
        build_ice_server_config(
            DEVICE,
            environ={
                "VOICEASSISTANT_TURN_URLS": urls,
                "VOICEASSISTANT_TURN_SHARED_SECRET": "s" * 48,
            },
            now_seconds=NOW,
        )


def test_turn_requires_long_shared_secret():
    with pytest.raises(IceConfigurationError, match="shared secret"):
        build_ice_server_config(
            DEVICE,
            environ={
                "VOICEASSISTANT_TURN_URLS": "turn:turn.example.test:3478",
                "VOICEASSISTANT_TURN_SHARED_SECRET": "too-short",
            },
            now_seconds=NOW,
        )


def test_rejects_unbounded_ttl_and_invalid_device_id():
    with pytest.raises(IceConfigurationError, match="TTL"):
        build_ice_server_config(
            DEVICE,
            environ={
                "VOICEASSISTANT_STUN_URLS": "stun:stun.example.test:3478",
                "VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS": "99999",
            },
            now_seconds=NOW,
        )
    with pytest.raises(IceConfigurationError, match="device ID"):
        build_ice_server_config("not-a-device", environ={
            "VOICEASSISTANT_STUN_URLS": "stun:stun.example.test:3478",
        }, now_seconds=NOW)


def test_requires_at_least_one_ice_server():
    with pytest.raises(IceConfigurationError, match="No STUN or TURN"):
        build_ice_server_config(DEVICE, environ={}, now_seconds=NOW)

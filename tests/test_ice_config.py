import base64
import hashlib
import hmac

import pytest

from mobile_api.ice_config import IceConfigurationError, build_ice_server_config


DEVICE = "a" * 32


def test_builds_stun_and_short_lived_per_device_turn_credentials():
    secret = "s" * 48
    config = build_ice_server_config(
        DEVICE,
        environ={
            "VOICEASSISTANT_STUN_URLS": "stun:stun.example.net:3478",
            "VOICEASSISTANT_TURN_URLS": "turn:turn.example.net:3478,turns:turn.example.net:5349",
            "VOICEASSISTANT_TURN_SHARED_SECRET": secret,
        },
        now_seconds=1_800_000_000,
    )
    assert config[0] == {"urls": ["stun:stun.example.net:3478"]}
    turn = config[1]
    assert turn["urls"] == ["turn:turn.example.net:3478", "turns:turn.example.net:5349"]
    assert turn["username"] == f"{1_800_000_000 + 4 * 60 * 60 + 300}:{DEVICE}"
    expected = base64.b64encode(
        hmac.new(secret.encode(), turn["username"].encode(), hashlib.sha1).digest()
    ).decode()
    assert turn["credential"] == expected
    assert secret not in str(config)


def test_stun_only_does_not_require_turn_secret():
    assert build_ice_server_config(
        DEVICE,
        environ={"VOICEASSISTANT_STUN_URLS": "stuns:stun.example.net"},
        now_seconds=100,
    ) == [{"urls": ["stuns:stun.example.net"]}]


@pytest.mark.parametrize("env", [
    {"VOICEASSISTANT_TURN_URLS": "turn:turn.example.net:3478"},
    {
        "VOICEASSISTANT_TURN_URLS": "https://turn.example.net",
        "VOICEASSISTANT_TURN_SHARED_SECRET": "s" * 48,
    },
    {
        "VOICEASSISTANT_STUN_URLS": "turn:turn.example.net:3478",
    },
    {
        "VOICEASSISTANT_STUN_URLS": "stun:stun.example.net?secret=x",
    },
])
def test_rejects_unsafe_or_incomplete_ice_configuration(env):
    with pytest.raises(IceConfigurationError):
        build_ice_server_config(DEVICE, environ=env)


def test_turn_credentials_cover_the_configured_active_session():
    config = build_ice_server_config(
        DEVICE,
        environ={
            "VOICEASSISTANT_TURN_URLS": "turn:turn.example.net:3478",
            "VOICEASSISTANT_TURN_SHARED_SECRET": "s" * 48,
        },
        now_seconds=1000,
        session_ttl_seconds=7200,
    )
    assert config[0]["username"] == f"{1000 + 7200 + 300}:{DEVICE}"


def test_rejects_invalid_mobile_id_and_short_shared_secret():
    with pytest.raises(IceConfigurationError, match="mobile device"):
        build_ice_server_config("not-an-id", environ={})
    with pytest.raises(IceConfigurationError, match="minimum 32"):
        build_ice_server_config(
            DEVICE,
            environ={
                "VOICEASSISTANT_TURN_URLS": "turn:turn.example.net",
                "VOICEASSISTANT_TURN_SHARED_SECRET": "short",
            },
        )

"""Authorization-code token exchange and ID-token nonce regressions."""
from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from security.oidc_token_exchange import (
    OIDCTokenEndpointConfiguration,
    OIDCTokenExchangeError,
    exchange_authorization_code,
)

ISSUER = "https://id.example.test/realms/voiceassistant"


class _Response:
    status = 200
    headers = {"Content-Type": "application/json"}
    def __init__(self, payload):
        self.payload = payload
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False
    def read(self, limit):
        return self.payload[:limit]


class _Opener:
    def __init__(self, payload):
        self.payload = payload
        self.request = None
        self.timeout = None
    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        return _Response(self.payload)


def _config(**overrides):
    values = {
        "issuer": ISSUER,
        "token_endpoint": ISSUER + "/protocol/openid-connect/token",
        "client_id": "voiceassistant-web",
        "redirect_uri": "https://app.example.test/identity/callback",
    }
    values.update(overrides)
    return OIDCTokenEndpointConfiguration(**values)


def test_exchange_posts_code_pkce_and_client_credentials_without_redirect():
    opener = _Opener(json.dumps({
        "id_token": "signed.id.token",
        "access_token": "access",
        "refresh_token": "refresh",
        "token_type": "Bearer",
        "expires_in": 300,
    }).encode())
    result = exchange_authorization_code(
        _config(client_secret="client-secret"),
        code="one-time-code",
        redirect_uri="https://app.example.test/identity/callback",
        code_verifier="v" * 64,
        opener=opener,
    )
    assert result.id_token == "signed.id.token"
    assert result.access_token == "access"
    assert result.refresh_token == "refresh"
    assert result.expires_in == 300
    fields = parse_qs(opener.request.data.decode())
    assert fields["grant_type"] == ["authorization_code"]
    assert fields["code"] == ["one-time-code"]
    assert fields["code_verifier"] == ["v" * 64]
    assert fields["client_secret"] == ["client-secret"]
    assert opener.request.get_method() == "POST"


@pytest.mark.parametrize("payload", [
    {},
    {"id_token": ""},
    {"id_token": "id", "access_token": "access"},
    {"id_token": "id", "access_token": "access", "token_type": []},
    {"id_token": "id", "expires_in": True},
    {"id_token": "id", "refresh_token": "x" * 17000},
])
def test_exchange_rejects_invalid_token_responses(payload):
    opener = _Opener(json.dumps(payload).encode())
    with pytest.raises(OIDCTokenExchangeError):
        exchange_authorization_code(
            _config(), code="code", redirect_uri="https://app.example.test/identity/callback",
            code_verifier="v" * 64, opener=opener,
        )


@pytest.mark.parametrize("kwargs", [
    {"code": "bad\ncode"},
    {"code_verifier": "short"},
    {"redirect_uri": "http://app.example.test/callback"},
    {"redirect_uri": "https://attacker.example/callback"},
])
def test_exchange_rejects_invalid_request_inputs(kwargs):
    values = {"code": "valid-code", "code_verifier": "v" * 64,
              "redirect_uri": "https://app.example.test/callback"}
    values.update(kwargs)
    with pytest.raises(OIDCTokenExchangeError):
        exchange_authorization_code(_config(), **values,
                                    opener=_Opener(b'{"id_token":"id"}'))

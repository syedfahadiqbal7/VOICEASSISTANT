from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from mobile_api import human_auth


def _request(authorization=None):
    headers = {}
    if authorization is not None:
        headers["authorization"] = authorization
    return SimpleNamespace(headers=headers)


@pytest.mark.parametrize("header", [
    None,
    "",
    "Basic abc",
    "Bearer",
    "Bearer one two",
    "Bearer token\nInjected",
])
def test_bearer_header_rejects_missing_or_malformed_credentials(header):
    with pytest.raises(HTTPException) as error:
        human_auth._bearer_token(header)
    assert error.value.status_code == 401
    assert error.value.headers["WWW-Authenticate"] == "Bearer"


def test_bearer_header_accepts_case_insensitive_scheme():
    assert human_auth._bearer_token("bEaReR eyJhbGciOiJSUzI1NiJ9") == "eyJhbGciOiJSUzI1NiJ9"


def test_bearer_header_rejects_oversized_token():
    with pytest.raises(HTTPException) as error:
        human_auth._bearer_token("Bearer " + "a" * (16 * 1024 + 1))
    assert error.value.status_code == 401


def test_missing_oidc_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_OIDC_JWKS_URI", raising=False)
    with pytest.raises(HTTPException) as error:
        human_auth.authenticate_human_request(_request("Bearer token"))
    assert error.value.status_code == 503


def test_invalid_oidc_configuration_fails_closed(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_OIDC_ISSUER", "http://identity.example.test/realm")
    monkeypatch.setenv("VOICEASSISTANT_OIDC_AUDIENCE", "voiceassistant-api")
    monkeypatch.setenv("VOICEASSISTANT_OIDC_JWKS_URI", "http://identity.example.test/jwks")
    human_auth._verifier_for.cache_clear()
    with pytest.raises(HTTPException) as error:
        human_auth.authenticate_human_request(_request("Bearer token"))
    assert error.value.status_code == 503
    human_auth._verifier_for.cache_clear()


def test_verified_actor_is_returned_without_token_authorization_claims(monkeypatch):
    actor = SimpleNamespace(
        issuer="https://identity.example.test/realm",
        subject="stable-subject",
        email="verified@example.test",
        display_name="Verified User",
    )

    class FakeVerifier:
        def verify(self, token):
            assert token == "valid-token"
            return actor

    monkeypatch.setattr(human_auth, "_configured_verifier", lambda: FakeVerifier())
    resolved = human_auth.authenticate_human_request(_request("Bearer valid-token"))
    assert human_auth.actor_response(resolved) == {
        "issuer": actor.issuer,
        "subject": actor.subject,
        "email": actor.email,
        "display_name": actor.display_name,
    }
    assert "roles" not in human_auth.actor_response(resolved)
    assert "workspace_id" not in human_auth.actor_response(resolved)


def test_invalid_token_is_normalized_to_401_without_details(monkeypatch):
    from security.oidc import OIDCVerificationError

    class FakeVerifier:
        def verify(self, _token):
            raise OIDCVerificationError("sensitive verifier detail")

    monkeypatch.setattr(human_auth, "_configured_verifier", lambda: FakeVerifier())
    with pytest.raises(HTTPException) as error:
        human_auth.authenticate_human_request(_request("Bearer invalid-token"))
    assert error.value.status_code == 401
    assert error.value.detail == "Bearer token is invalid or expired"
    assert "sensitive" not in error.value.detail

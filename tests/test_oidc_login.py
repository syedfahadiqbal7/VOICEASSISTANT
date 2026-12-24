"""Regression tests for OIDC authorization-code state and PKCE transactions."""
from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from security.oidc_login import (
    OIDCLoginConfiguration,
    OIDCLoginError,
    OIDCLoginTransactionStore,
)

ISSUER = "https://id.example.test/realms/voiceassistant"


def _config(**overrides):
    values = {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/protocol/openid-connect/auth",
        "client_id": "voiceassistant-web",
        "redirect_uri": "https://app.example.test/identity/callback",
    }
    values.update(overrides)
    return OIDCLoginConfiguration(**values)


def test_begin_creates_authorization_code_nonce_and_s256_pkce_request():
    store = OIDCLoginTransactionStore(clock=lambda: 1000)
    transaction = store.begin(_config())
    query = parse_qs(urlsplit(transaction.authorization_url).query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["voiceassistant-web"]
    assert query["redirect_uri"] == ["https://app.example.test/identity/callback"]
    assert query["state"] == [transaction.state]
    assert query["nonce"] == [transaction.nonce]
    assert query["code_challenge_method"] == ["S256"]
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(transaction.code_verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    assert query["code_challenge"] == [expected]
    assert transaction.expires_at == 1300


def test_callback_consumes_state_once_and_returns_verifier_and_nonce():
    store = OIDCLoginTransactionStore(clock=lambda: 1000)
    transaction = store.begin(_config())
    result = store.consume_callback(state=transaction.state, code="auth-code-123")
    assert result.code == "auth-code-123"
    assert result.nonce == transaction.nonce
    assert result.code_verifier == transaction.code_verifier
    with pytest.raises(OIDCLoginError, match="unknown, expired or already used"):
        store.consume_callback(state=transaction.state, code="auth-code-123")


def test_callback_rejects_unknown_state_and_code_injection():
    store = OIDCLoginTransactionStore(clock=lambda: 1000)
    transaction = store.begin(_config())
    with pytest.raises(OIDCLoginError):
        store.consume_callback(state="x" * 40, code="authorization-code")
    with pytest.raises(OIDCLoginError, match="code is invalid"):
        store.consume_callback(state=transaction.state, code="bad\ncode")


def test_provider_error_consumes_state_and_does_not_allow_replay():
    store = OIDCLoginTransactionStore(clock=lambda: 1000)
    transaction = store.begin(_config())
    with pytest.raises(OIDCLoginError, match="provider rejected"):
        store.consume_callback(state=transaction.state, error="access_denied")
    with pytest.raises(OIDCLoginError, match="unknown, expired or already used"):
        store.consume_callback(state=transaction.state, code="late-code")


def test_callback_requires_exactly_one_code_or_error():
    store = OIDCLoginTransactionStore(clock=lambda: 1000)
    transaction = store.begin(_config())
    with pytest.raises(OIDCLoginError):
        store.consume_callback(state=transaction.state)
    # Invalid callback shape does not consume a valid transaction.
    assert store.pending_count() == 1


def test_expired_state_is_rejected_and_pruned():
    now = [1000]
    store = OIDCLoginTransactionStore(clock=lambda: now[0])
    transaction = store.begin(_config())
    now[0] = transaction.expires_at
    with pytest.raises(OIDCLoginError, match="unknown, expired or already used"):
        store.consume_callback(state=transaction.state, code="late-code")
    assert store.pending_count() == 0


def test_pending_capacity_is_bounded():
    store = OIDCLoginTransactionStore(max_pending=1, clock=lambda: 1000)
    store.begin(_config())
    with pytest.raises(OIDCLoginError, match="capacity"):
        store.begin(_config())


@pytest.mark.parametrize("overrides", [
    {"issuer": "http://id.example.test/realm"},
    {"authorization_endpoint": "https://other.example.test/auth"},
    {"client_id": ""},
    {"redirect_uri": "http://app.example.test/callback"},
    {"scopes": ("profile",)},
    {"transaction_ttl_seconds": 10},
])
def test_unsafe_oidc_login_configuration_is_rejected(overrides):
    with pytest.raises(ValueError):
        _config(**overrides)

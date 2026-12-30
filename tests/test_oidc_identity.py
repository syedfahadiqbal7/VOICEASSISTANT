"""Strict OIDC token verification regressions."""
from __future__ import annotations

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from security.oidc import (
    OIDCConfiguration,
    OIDCVerificationError,
    OIDCTokenVerifier,
)

ISSUER = "https://id.example.test/realms/voiceassistant"
AUDIENCE = "voiceassistant-api"
JWKS_URI = ISSUER + "/protocol/openid-connect/certs"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()
    jwk = {
        "kid": "test-key",
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "key_ops": ["verify"],
        "n": _b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": _b64(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
    }
    return private, jwk


def _jwks(*keys):
    return json.dumps({"keys": list(keys)}).encode()


def _token(private, claims=None, *, kid="test-key", alg="RS256", extra_header=None):
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "sub": "user-123",
        "aud": AUDIENCE,
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
        "email": "verified@example.test",
        "email_verified": True,
        "name": "Verified User",
    }
    payload.update(claims or {})
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    header.update(extra_header or {})
    head = _b64(json.dumps(header, separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}".encode()
    signature = private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(signature)}"


def _verifier(jwk, *, now=None, loader=None, config=None):
    configuration = config or OIDCConfiguration(ISSUER, AUDIENCE, JWKS_URI)
    clock = (lambda: now) if now is not None else time.time
    return OIDCTokenVerifier(
        configuration,
        jwks_loader=loader or (lambda: _jwks(jwk)),
        clock=clock,
    )


def test_valid_token_returns_minimal_verified_actor_without_trusting_roles():
    private, jwk = _keypair()
    actor = _verifier(jwk).verify(_token(private))
    assert actor.issuer == ISSUER
    assert actor.subject == "user-123"
    assert actor.email == "verified@example.test"
    assert actor.display_name == "Verified User"
    assert not hasattr(actor, "role")
    assert not hasattr(actor, "workspace_id")


@pytest.mark.parametrize("claims", [
    {"iss": "https://attacker.example/realms/voiceassistant"},
    {"aud": "other-client"},
    {"exp": int(time.time()) - 120},
    {"nbf": int(time.time()) + 600},
    {"iat": int(time.time()) + 600},
    {"exp": int(time.time()) + 90000},
    {"sub": ""},
])
def test_invalid_identity_claims_are_rejected(claims):
    private, jwk = _keypair()
    with pytest.raises(OIDCVerificationError):
        _verifier(jwk).verify(_token(private, claims))


def test_invalid_signature_is_rejected():
    private, jwk = _keypair()
    other, _ = _keypair()
    with pytest.raises(OIDCVerificationError, match="signature"):
        _verifier(jwk).verify(_token(other))


def test_non_rs256_algorithm_is_rejected_before_key_use():
    private, jwk = _keypair()
    with pytest.raises(OIDCVerificationError, match="RS256"):
        _verifier(jwk).verify(_token(private, alg="none"))


def test_duplicate_json_properties_are_rejected():
    private, jwk = _keypair()
    header = _b64(b'{"alg":"RS256","kid":"test-key","kid":"attacker"}')
    body = _b64(json.dumps({
        "iss": ISSUER, "sub": "user-123", "aud": AUDIENCE,
        "iat": int(time.time()), "exp": int(time.time()) + 300,
    }).encode())
    signing_input = f"{header}.{body}".encode()
    signature = private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    with pytest.raises(OIDCVerificationError, match="duplicate"):
        _verifier(jwk).verify(f"{header}.{body}.{_b64(signature)}")


def test_unknown_kid_refreshes_jwks_once_for_key_rotation():
    old_private, old_jwk = _keypair()
    new_private, new_jwk = _keypair()
    new_jwk["kid"] = "rotated-key"
    responses = iter([_jwks(old_jwk), _jwks(new_jwk)])
    calls = []
    verifier = _verifier(old_jwk, loader=lambda: (calls.append(True), next(responses))[1])
    assert verifier.verify(_token(old_private)).subject == "user-123"
    token = _token(new_private, kid="rotated-key")
    assert verifier.verify(token).subject == "user-123"
    assert len(calls) == 2


def test_weak_rsa_jwks_key_is_rejected():
    private, jwk = _keypair()
    numbers = private.public_key().public_numbers()
    weak = dict(jwk, n=_b64((numbers.n & ((1 << 1023) - 1)).to_bytes(128, "big")))
    with pytest.raises(OIDCVerificationError):
        _verifier(weak)._load_keys()


def test_configuration_rejects_cross_origin_jwks_and_http_issuer():
    with pytest.raises(ValueError, match="same HTTPS origin"):
        OIDCConfiguration(ISSUER, AUDIENCE, "https://attacker.example/jwks")
    with pytest.raises(ValueError, match="HTTPS"):
        OIDCConfiguration("http://id.example.test/realm", AUDIENCE, "http://id.example.test/jwks")


def test_unverified_email_is_not_returned():
    private, jwk = _keypair()
    actor = _verifier(jwk).verify(_token(private, {"email_verified": False}))
    assert actor.email is None


def test_expected_nonce_is_required_and_compared_for_login_tokens():
    private, jwk = _keypair()
    verifier = _verifier(jwk)
    with pytest.raises(OIDCVerificationError, match="nonce"):
        verifier.verify(_token(private), expected_nonce="transaction-nonce")
    token = _token(private, {"nonce": "transaction-nonce"})
    assert verifier.verify(token, expected_nonce="transaction-nonce").subject == "user-123"
    with pytest.raises(OIDCVerificationError, match="nonce"):
        verifier.verify(token, expected_nonce="different-nonce")

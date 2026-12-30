"""Strict OIDC JWT verification for self-hosted identity providers (Keycloak-compatible).

This module verifies identity only. Workspace membership, roles, permissions and
approval decisions must be resolved separately from trusted application storage.
"""
from __future__ import annotations

import base64
import hmac
import json
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_TOKEN_BYTES = 16 * 1024
_MAX_JWKS_BYTES = 256 * 1024
_MIN_RSA_BITS = 2048


class OIDCVerificationError(ValueError):
    """Token or identity-provider metadata failed strict verification."""


@dataclass(frozen=True)
class OIDCConfiguration:
    issuer: str
    audience: str
    jwks_uri: str
    clock_skew_seconds: int = 60
    jwks_ttl_seconds: int = 300
    max_token_lifetime_seconds: int = 3600
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        issuer = _https_url(self.issuer, "issuer")
        jwks = _https_url(self.jwks_uri, "JWKS URI")
        if (urlsplit(issuer).scheme, urlsplit(issuer).netloc) != (
            urlsplit(jwks).scheme, urlsplit(jwks).netloc
        ):
            raise ValueError("OIDC JWKS URI must use the same HTTPS origin as the issuer")
        if not isinstance(self.audience, str) or not self.audience.strip() or len(self.audience) > 256:
            raise ValueError("OIDC audience must be a non-empty string up to 256 characters")
        for name, value, low, high in (
            ("clock skew", self.clock_skew_seconds, 0, 300),
            ("JWKS cache TTL", self.jwks_ttl_seconds, 1, 3600),
            ("maximum token lifetime", self.max_token_lifetime_seconds, 60, 86400),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"OIDC {name} is outside the supported range")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)):
            raise ValueError("OIDC timeout must be numeric")
        if not 0.1 <= float(self.timeout_seconds) <= 30:
            raise ValueError("OIDC timeout must be between 0.1 and 30 seconds")


@dataclass(frozen=True)
class VerifiedActor:
    """Minimal identity established by cryptographic token verification."""
    issuer: str
    subject: str
    email: str | None = None
    display_name: str | None = None


def _https_url(value: str, label: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError(f"OIDC {label} must be a valid HTTPS URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username
        or parsed.password or parsed.fragment or parsed.query
    ):
        raise ValueError(f"OIDC {label} must be an HTTPS URL without credentials, query or fragment")
    return value.rstrip("/")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OIDCVerificationError("OIDC JSON contains a duplicate property")
        result[key] = value
    return result


def _decode_segment(segment: str, label: str, max_bytes: int) -> bytes:
    if not isinstance(segment, str) or not segment or not _B64URL.fullmatch(segment):
        raise OIDCVerificationError(f"OIDC {label} encoding is malformed")
    try:
        raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (ValueError, base64.binascii.Error) as error:
        raise OIDCVerificationError(f"OIDC {label} encoding is malformed") from error
    if len(raw) > max_bytes or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != segment:
        raise OIDCVerificationError(f"OIDC {label} encoding is non-canonical or oversized")
    return raw


def _json_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise OIDCVerificationError(f"OIDC {label} is not valid UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise OIDCVerificationError(f"OIDC {label} must be a JSON object")
    return value


def _fetch_jwks(uri: str, timeout: float) -> bytes:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, response, code, message, headers, new_url):
            return None

    request = urllib.request.Request(
        uri,
        headers={"Accept": "application/json", "User-Agent": "VoiceAssistant-OIDC/1"},
        method="GET",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        NoRedirect(),
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise OIDCVerificationError("OIDC JWKS endpoint returned an unexpected status")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type not in {"application/json", "application/jwk-set+json"}:
                raise OIDCVerificationError("OIDC JWKS endpoint returned an unexpected content type")
            declared = response.headers.get("Content-Length")
            if declared:
                try:
                    if int(declared) > _MAX_JWKS_BYTES:
                        raise OIDCVerificationError("OIDC JWKS response exceeds its size limit")
                except ValueError as error:
                    raise OIDCVerificationError("OIDC JWKS content length is invalid") from error
            body = response.read(_MAX_JWKS_BYTES + 1)
    except OIDCVerificationError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise OIDCVerificationError("OIDC JWKS endpoint could not be reached securely") from error
    if len(body) > _MAX_JWKS_BYTES:
        raise OIDCVerificationError("OIDC JWKS response exceeds its size limit")
    return body


class OIDCTokenVerifier:
    """Verify RS256 OIDC JWTs against a bounded, same-origin JWKS cache."""

    def __init__(
        self,
        configuration: OIDCConfiguration,
        *,
        jwks_loader: Callable[[], bytes] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.configuration = configuration
        self._loader = jwks_loader or (
            lambda: _fetch_jwks(configuration.jwks_uri, float(configuration.timeout_seconds))
        )
        self._clock = clock
        self._cache_clock = time.monotonic
        self._lock = threading.RLock()
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._loaded_at = 0.0

    def _load_keys(self, *, force: bool = False) -> dict[str, rsa.RSAPublicKey]:
        with self._lock:
            now = self._cache_clock()
            if not force and self._keys and now - self._loaded_at < self.configuration.jwks_ttl_seconds:
                return self._keys
            try:
                raw = self._loader()
            except Exception as error:
                if isinstance(error, OIDCVerificationError):
                    raise
                raise OIDCVerificationError("OIDC signing keys are unavailable") from error
            if not isinstance(raw, bytes) or len(raw) > _MAX_JWKS_BYTES:
                raise OIDCVerificationError("OIDC JWKS response is invalid or oversized")
            document = _json_object(raw, "JWKS")
            entries = document.get("keys")
            if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
                raise OIDCVerificationError("OIDC JWKS must contain between 1 and 64 keys")
            parsed: dict[str, rsa.RSAPublicKey] = {}
            for item in entries:
                if not isinstance(item, dict):
                    raise OIDCVerificationError("OIDC JWKS contains an invalid key")
                kid = item.get("kid")
                if not isinstance(kid, str) or not kid or len(kid) > 256 or kid in parsed:
                    raise OIDCVerificationError("OIDC JWKS contains a missing or duplicate key ID")
                if item.get("kty") != "RSA" or item.get("use", "sig") != "sig":
                    continue
                if item.get("alg") not in (None, "RS256"):
                    continue
                if "key_ops" in item and item["key_ops"] != ["verify"]:
                    continue
                n_raw = _decode_segment(item.get("n"), "JWKS modulus", 1024)
                e_raw = _decode_segment(item.get("e"), "JWKS exponent", 8)
                n = int.from_bytes(n_raw, "big")
                e = int.from_bytes(e_raw, "big")
                if n.bit_length() < _MIN_RSA_BITS or e < 3 or e % 2 == 0:
                    raise OIDCVerificationError("OIDC JWKS contains a weak RSA signing key")
                try:
                    parsed[kid] = rsa.RSAPublicNumbers(e, n).public_key()
                except ValueError as error:
                    raise OIDCVerificationError("OIDC JWKS contains an invalid RSA public key") from error
            if not parsed:
                raise OIDCVerificationError("OIDC JWKS has no supported RS256 signing keys")
            self._keys = parsed
            self._loaded_at = now
            return self._keys

    def verify(self, token: str, *, expected_nonce: str | None = None) -> VerifiedActor:
        if not isinstance(token, str) or not token or len(token.encode("utf-8")) > _MAX_TOKEN_BYTES:
            raise OIDCVerificationError("OIDC token is missing or exceeds its size limit")
        parts = token.split(".")
        if len(parts) != 3:
            raise OIDCVerificationError("OIDC token must have exactly three JWT segments")
        try:
            signing_input = (parts[0] + "." + parts[1]).encode("ascii", errors="strict")
        except UnicodeEncodeError as error:
            raise OIDCVerificationError("OIDC token contains non-ASCII JWT segments") from error
        header = _json_object(_decode_segment(parts[0], "header", 4096), "header")
        claims = _json_object(_decode_segment(parts[1], "claims", 12 * 1024), "claims")
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise OIDCVerificationError("Only RS256 OIDC tokens with a key ID are accepted")
        if header.get("typ") not in (None, "JWT", "at+jwt") or any(
            key in header for key in ("crit", "b64", "zip")
        ):
            raise OIDCVerificationError("OIDC token uses an unsupported protected header")
        kid = header["kid"]
        if not kid or len(kid) > 256:
            raise OIDCVerificationError("OIDC token key ID is invalid")
        keys = self._load_keys()
        key = keys.get(kid)
        if key is None:
            keys = self._load_keys(force=True)
            key = keys.get(kid)
        if key is None:
            raise OIDCVerificationError("OIDC token references an unknown signing key")
        signature = _decode_segment(parts[2], "signature", 1024)
        try:
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except Exception as error:
            raise OIDCVerificationError("OIDC token signature verification failed") from error

        if expected_nonce is not None:
            nonce = claims.get("nonce")
            if (not isinstance(expected_nonce, str) or not expected_nonce
                    or len(expected_nonce) > 256 or not isinstance(nonce, str)
                    or not hmac.compare_digest(nonce, expected_nonce)):
                raise OIDCVerificationError("OIDC token nonce does not match the login transaction")

        cfg = self.configuration
        if claims.get("iss") != cfg.issuer:
            raise OIDCVerificationError("OIDC token issuer does not match configuration")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
            raise OIDCVerificationError("OIDC token subject is invalid")
        audience = claims.get("aud")
        if isinstance(audience, str):
            audiences = [audience]
        elif isinstance(audience, list) and audience and all(
            isinstance(item, str) and item for item in audience
        ):
            audiences = audience
        else:
            raise OIDCVerificationError("OIDC token audience is invalid")
        if cfg.audience not in audiences:
            raise OIDCVerificationError("OIDC token audience does not match configuration")
        azp = claims.get("azp")
        if len(audiences) > 1 and azp != cfg.audience:
            raise OIDCVerificationError("OIDC token authorized party is missing or invalid")
        if azp is not None and azp != cfg.audience:
            raise OIDCVerificationError("OIDC token authorized party does not match configuration")

        now = self._clock()
        skew = cfg.clock_skew_seconds
        exp = claims.get("exp")
        issued = claims.get("iat")
        nbf = claims.get("nbf", issued)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (exp, issued, nbf)):
            raise OIDCVerificationError("OIDC token time claims are invalid")
        if exp <= now - skew:
            raise OIDCVerificationError("OIDC token has expired")
        if nbf > now + skew:
            raise OIDCVerificationError("OIDC token is not active yet")
        if issued > now + skew or exp <= issued:
            raise OIDCVerificationError("OIDC token issued-at or expiry is invalid")
        if exp - issued > cfg.max_token_lifetime_seconds:
            raise OIDCVerificationError("OIDC token lifetime exceeds the configured maximum")

        email = claims.get("email")
        if claims.get("email_verified") is not True or not isinstance(email, str) or len(email) > 254:
            email = None
        display_name = claims.get("name")
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name) > 200:
            display_name = None
        return VerifiedActor(
            issuer=cfg.issuer,
            subject=subject,
            email=email,
            display_name=display_name,
        )

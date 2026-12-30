"""Strict OIDC authorization-code transaction primitives.

This module creates short-lived state/nonce/PKCE transactions and consumes callback
state exactly once. It does not exchange codes or create authenticated sessions;
those operations belong to the next API integration layer.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit


class OIDCLoginError(ValueError):
    """An OIDC login transaction or callback is invalid, expired or replayed."""


def _https_url(value: str, label: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError(f"{label} must be a valid HTTPS URL")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.fragment):
        raise ValueError(f"{label} must be an HTTPS URL without credentials or fragment")
    return value


@dataclass(frozen=True)
class OIDCLoginConfiguration:
    issuer: str
    authorization_endpoint: str
    client_id: str
    redirect_uri: str
    scopes: tuple[str, ...] = ("openid", "profile", "email")
    transaction_ttl_seconds: int = 300

    def __post_init__(self) -> None:
        issuer = _https_url(self.issuer, "OIDC issuer")
        endpoint = _https_url(self.authorization_endpoint, "Authorization endpoint")
        redirect = _https_url(self.redirect_uri, "OIDC redirect URI")
        issuer_origin = (urlsplit(issuer).scheme, urlsplit(issuer).netloc)
        endpoint_origin = (urlsplit(endpoint).scheme, urlsplit(endpoint).netloc)
        if issuer_origin != endpoint_origin:
            raise ValueError("Authorization endpoint must use the configured issuer origin")
        if not isinstance(self.client_id, str) or not self.client_id.strip() or len(self.client_id) > 256:
            raise ValueError("OIDC client ID must be a non-empty string up to 256 characters")
        if not isinstance(self.scopes, tuple) or not self.scopes or len(self.scopes) > 16:
            raise ValueError("OIDC scopes must be a non-empty tuple of at most 16 entries")
        if any(not isinstance(scope, str) or not scope or len(scope) > 64
               or not scope.replace("-", "").replace("_", "").isalnum()
               for scope in self.scopes):
            raise ValueError("OIDC scope contains an invalid value")
        if "openid" not in self.scopes:
            raise ValueError("OIDC authorization requires the openid scope")
        if type(self.transaction_ttl_seconds) is not int or not 60 <= self.transaction_ttl_seconds <= 600:
            raise ValueError("OIDC transaction lifetime must be between 60 and 600 seconds")
        object.__setattr__(self, "issuer", issuer.rstrip("/"))
        object.__setattr__(self, "authorization_endpoint", endpoint)
        object.__setattr__(self, "redirect_uri", redirect)


@dataclass(frozen=True)
class OIDCLoginTransaction:
    state: str
    nonce: str
    code_verifier: str
    authorization_url: str
    expires_at: int


@dataclass(frozen=True)
class OIDCConsumedCallback:
    code: str
    nonce: str
    code_verifier: str


class OIDCLoginTransactionStore:
    """Bounded process-local one-time state store; restart invalidates pending logins."""

    def __init__(self, *, max_pending: int = 256, clock=time.time):
        if type(max_pending) is not int or not 1 <= max_pending <= 4096:
            raise ValueError("max_pending must be between 1 and 4096")
        self._max_pending = max_pending
        self._clock = clock
        self._pending: dict[str, dict] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    def _prune(self, now: int) -> None:
        for key in [key for key, item in self._pending.items() if item["expires_at"] <= now]:
            self._pending.pop(key, None)

    def begin(self, configuration: OIDCLoginConfiguration, *, browser_binding: str | None = None) -> OIDCLoginTransaction:
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        if browser_binding is not None and (not isinstance(browser_binding, str) or not 32 <= len(browser_binding) <= 128):
            raise OIDCLoginError("OIDC browser binding is invalid")
        now = int(self._clock())
        expires = now + configuration.transaction_ttl_seconds
        query = urlencode({
            "client_id": configuration.client_id,
            "redirect_uri": configuration.redirect_uri,
            "response_type": "code",
            "scope": " ".join(configuration.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        authorization_url = configuration.authorization_endpoint + ("&" if "?" in configuration.authorization_endpoint else "?") + query
        with self._lock:
            self._prune(now)
            if len(self._pending) >= self._max_pending:
                raise OIDCLoginError("OIDC login transaction capacity reached")
            state_hash = self._digest(state)
            self._pending[state_hash] = {
                "nonce": nonce,
                "code_verifier": verifier,
                "expires_at": expires,
                "browser_binding_digest": self._digest(browser_binding) if browser_binding is not None else None,
            }
        return OIDCLoginTransaction(state, nonce, verifier, authorization_url, expires)

    def consume_callback(self, *, state: str, code: str | None = None,
                         error: str | None = None, browser_binding: str | None = None) -> OIDCConsumedCallback:
        if not isinstance(state, str) or not 32 <= len(state) <= 128:
            raise OIDCLoginError("OIDC callback state is missing or invalid")
        if (code is None) == (error is None):
            raise OIDCLoginError("OIDC callback must contain exactly one code or error")
        if error is not None:
            # Consume a valid state even when the provider returns an error, preventing replay.
            self._consume_state(state, browser_binding=browser_binding)
            if not isinstance(error, str) or not error or len(error) > 128:
                raise OIDCLoginError("OIDC provider error is invalid")
            raise OIDCLoginError("OIDC provider rejected the authorization request")
        if not isinstance(code, str) or not code or len(code) > 4096 or any(ord(c) < 0x21 or ord(c) > 0x7e for c in code):
            raise OIDCLoginError("OIDC authorization code is invalid")
        record = self._consume_state(state, browser_binding=browser_binding)
        return OIDCConsumedCallback(code=code, nonce=record["nonce"], code_verifier=record["code_verifier"])

    def _consume_state(self, state: str, *, browser_binding: str | None = None) -> dict:
        try:
            state_hash = self._digest(state)
        except (UnicodeEncodeError, AttributeError) as error:
            raise OIDCLoginError("OIDC callback state is invalid") from error
        now = int(self._clock())
        with self._lock:
            self._prune(now)
            record = self._pending.pop(state_hash, None)
            if record is None:
                raise OIDCLoginError("OIDC callback state is unknown, expired or already used")
            expected_binding = record.get("browser_binding_digest")
            if expected_binding is not None:
                if not isinstance(browser_binding, str) or not 32 <= len(browser_binding) <= 128:
                    raise OIDCLoginError("OIDC callback browser binding is missing or invalid")
                if not hmac.compare_digest(expected_binding, self._digest(browser_binding)):
                    raise OIDCLoginError("OIDC callback browser binding does not match")
            return record

    def pending_count(self) -> int:
        with self._lock:
            self._prune(int(self._clock()))
            return len(self._pending)

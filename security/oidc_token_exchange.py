"""Bounded OIDC authorization-code exchange over HTTPS.

The exchange never follows redirects, never logs credentials/tokens, and returns
tokens only to the trusted server-side caller for subsequent encrypted storage.
"""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit


class OIDCTokenExchangeError(ValueError):
    """The authorization-code exchange failed or returned an unsafe response."""


@dataclass(frozen=True)
class OIDCTokenEndpointConfiguration:
    issuer: str
    token_endpoint: str
    client_id: str
    redirect_uri: str
    client_secret: str | None = None
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        for label, value in (("issuer", self.issuer), ("token endpoint", self.token_endpoint)):
            if (not isinstance(value, str) or len(value) > 2048
                    or urlsplit(value).scheme != "https"
                    or not urlsplit(value).hostname
                    or urlsplit(value).username or urlsplit(value).password
                    or urlsplit(value).fragment or urlsplit(value).query):
                raise ValueError(f"OIDC {label} must be a valid HTTPS URL")
        issuer = urlsplit(self.issuer)
        endpoint = urlsplit(self.token_endpoint)
        if (issuer.scheme, issuer.netloc) != (endpoint.scheme, endpoint.netloc):
            raise ValueError("OIDC token endpoint must use the configured issuer origin")
        if not isinstance(self.client_id, str) or not self.client_id.strip() or len(self.client_id) > 256:
            raise ValueError("OIDC client ID must be a non-empty string up to 256 characters")
        redirect = urlsplit(self.redirect_uri) if isinstance(self.redirect_uri, str) else None
        if (redirect is None or redirect.scheme != "https" or not redirect.hostname
                or redirect.username or redirect.password or redirect.fragment or redirect.query
                or len(self.redirect_uri) > 2048):
            raise ValueError("OIDC redirect URI must be a fixed HTTPS URL without query or fragment")
        if self.client_secret is not None and (
            not isinstance(self.client_secret, str) or not self.client_secret or len(self.client_secret) > 4096
        ):
            raise ValueError("OIDC client secret is invalid")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or not 0.1 <= self.timeout_seconds <= 30:
            raise ValueError("OIDC token exchange timeout must be between 0.1 and 30 seconds")


@dataclass(frozen=True)
class OIDCTokenResponse:
    id_token: str
    access_token: str | None
    refresh_token: str | None
    expires_in: int | None


def _parse_response(raw: bytes) -> dict:
    if not isinstance(raw, bytes) or not raw or len(raw) > 64 * 1024:
        raise OIDCTokenExchangeError("OIDC token endpoint response is empty or oversized")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise OIDCTokenExchangeError("OIDC token response contains duplicate properties")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise OIDCTokenExchangeError("OIDC token endpoint returned invalid JSON") from error
    if not isinstance(value, dict):
        raise OIDCTokenExchangeError("OIDC token endpoint response must be an object")
    return value


def exchange_authorization_code(
    configuration: OIDCTokenEndpointConfiguration,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    opener=None,
) -> OIDCTokenResponse:
    """Exchange one authorization code using its PKCE verifier."""
    if not isinstance(code, str) or not code or len(code) > 4096 or any(ord(c) < 0x21 or ord(c) > 0x7e for c in code):
        raise OIDCTokenExchangeError("OIDC authorization code is invalid")
    if not isinstance(code_verifier, str) or not 43 <= len(code_verifier) <= 128 or any(
        c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~" for c in code_verifier
    ):
        raise OIDCTokenExchangeError("OIDC PKCE verifier is invalid")
    if redirect_uri != configuration.redirect_uri:
        raise OIDCTokenExchangeError("OIDC redirect URI does not match the configured callback")
    fields = {
        "grant_type": "authorization_code",
        "client_id": configuration.client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if configuration.client_secret is not None:
        fields["client_secret"] = configuration.client_secret
    request = urllib.request.Request(
        configuration.token_endpoint,
        data=urlencode(fields).encode("ascii"),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "VoiceAssistant-OIDC/1"},
        method="POST",
    )
    if opener is None:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, response, code, message, headers, new_url):
                return None
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            NoRedirect(),
        )
    try:
        with opener.open(request, timeout=float(configuration.timeout_seconds)) as response:
            if response.status != 200:
                raise OIDCTokenExchangeError("OIDC token endpoint returned an unexpected status")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise OIDCTokenExchangeError("OIDC token endpoint returned an unexpected content type")
            raw = response.read(64 * 1024 + 1)
    except OIDCTokenExchangeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise OIDCTokenExchangeError("OIDC token endpoint could not be reached securely") from error
    payload = _parse_response(raw)
    id_token = payload.get("id_token")
    if not isinstance(id_token, str) or not id_token or len(id_token) > 16 * 1024:
        raise OIDCTokenExchangeError("OIDC token response is missing a valid ID token")
    access = payload.get("access_token")
    refresh = payload.get("refresh_token")
    if access is not None and (not isinstance(access, str) or not access or len(access) > 16 * 1024):
        raise OIDCTokenExchangeError("OIDC access token is invalid")
    if refresh is not None and (not isinstance(refresh, str) or not refresh or len(refresh) > 16 * 1024):
        raise OIDCTokenExchangeError("OIDC refresh token is invalid")
    expires = payload.get("expires_in")
    if expires is not None and (type(expires) is not int or not 1 <= expires <= 86400):
        raise OIDCTokenExchangeError("OIDC token expiry is invalid")
    token_type = payload.get("token_type")
    if access is not None and (not isinstance(token_type, str) or token_type.lower() != "bearer"):
        raise OIDCTokenExchangeError("OIDC access token type is unsupported")
    return OIDCTokenResponse(id_token, access, refresh, expires)

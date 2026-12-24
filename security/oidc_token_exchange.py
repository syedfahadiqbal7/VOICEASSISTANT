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
    revocation_endpoint: str | None = None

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
        if self.revocation_endpoint is not None:
            if not isinstance(self.revocation_endpoint, str) or len(self.revocation_endpoint) > 2048:
                raise ValueError("OIDC revocation endpoint must be a valid HTTPS URL")
            revocation = urlsplit(self.revocation_endpoint)
            if (revocation.scheme != "https" or not revocation.hostname
                    or revocation.username or revocation.password
                    or revocation.fragment or revocation.query):
                raise ValueError("OIDC revocation endpoint must be a valid HTTPS URL")
            if (revocation.scheme, revocation.netloc) != (urlsplit(self.issuer).scheme, urlsplit(self.issuer).netloc):
                raise ValueError("OIDC revocation endpoint must use the configured issuer origin")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or not 0.1 <= self.timeout_seconds <= 30:
            raise ValueError("OIDC token exchange timeout must be between 0.1 and 30 seconds")


@dataclass(frozen=True)
class OIDCTokenResponse:
    id_token: str
    access_token: str | None
    refresh_token: str | None
    expires_in: int | None


@dataclass(frozen=True)
class OIDCRefreshResponse:
    """A refresh-grant response. The ID token is optional per RFC 6749 §6."""
    id_token: str | None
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


def _no_redirect_opener():
    """Build an HTTPS-only opener that rejects redirects and ignores proxies."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, response, code, message, headers, new_url):
            return None
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        NoRedirect(),
    )


def _post_token_request(endpoint: str, fields: dict, timeout, opener) -> bytes:
    """POST a form body to an OIDC endpoint and return the bounded JSON body."""
    request = urllib.request.Request(
        endpoint,
        data=urlencode(fields).encode("ascii"),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "VoiceAssistant-OIDC/1"},
        method="POST",
    )
    if opener is None:
        opener = _no_redirect_opener()
    try:
        with opener.open(request, timeout=float(timeout)) as response:
            if response.status != 200:
                raise OIDCTokenExchangeError("OIDC token endpoint returned an unexpected status")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise OIDCTokenExchangeError("OIDC token endpoint returned an unexpected content type")
            return response.read(64 * 1024 + 1)
    except OIDCTokenExchangeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise OIDCTokenExchangeError("OIDC token endpoint could not be reached securely") from error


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
    raw = _post_token_request(
        configuration.token_endpoint, fields, configuration.timeout_seconds, opener
    )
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


def _validate_opaque_token(value, label: str) -> None:
    if (not isinstance(value, str) or not value or len(value) > 16 * 1024
            or any(ord(c) < 0x20 or ord(c) > 0x7e for c in value)):
        raise OIDCTokenExchangeError(f"OIDC {label} is invalid")


def refresh_access_token(
    configuration: OIDCTokenEndpointConfiguration,
    *,
    refresh_token: str,
    scope: str | None = None,
    opener=None,
) -> OIDCRefreshResponse:
    """Exchange a refresh token for renewed tokens using the refresh grant.

    The ID token is optional in a refresh response. Providers that rotate refresh
    tokens return a new one; non-rotating providers omit it, leaving the caller to
    retain the current token.
    """
    _validate_opaque_token(refresh_token, "refresh token")
    fields = {
        "grant_type": "refresh_token",
        "client_id": configuration.client_id,
        "refresh_token": refresh_token,
    }
    if scope is not None:
        if (not isinstance(scope, str) or not scope or len(scope) > 512
                or any(ord(c) < 0x20 or ord(c) > 0x7e for c in scope)):
            raise OIDCTokenExchangeError("OIDC refresh scope is invalid")
        fields["scope"] = scope
    if configuration.client_secret is not None:
        fields["client_secret"] = configuration.client_secret
    raw = _post_token_request(
        configuration.token_endpoint, fields, configuration.timeout_seconds, opener
    )
    payload = _parse_response(raw)
    id_token = payload.get("id_token")
    if id_token is not None and (not isinstance(id_token, str) or not id_token or len(id_token) > 16 * 1024):
        raise OIDCTokenExchangeError("OIDC refresh response ID token is invalid")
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
    return OIDCRefreshResponse(id_token, access, refresh, expires)


def revoke_refresh_token(
    configuration: OIDCTokenEndpointConfiguration,
    *,
    refresh_token: str,
    opener=None,
) -> None:
    """Revoke a refresh token at the provider (RFC 7009).

    The configured revocation endpoint is required. A successful revocation returns
    HTTP 200, including for an already-invalid token; any redirect or error status is
    treated as a failure so the caller can fail closed and retry.
    """
    if configuration.revocation_endpoint is None:
        raise OIDCTokenExchangeError("OIDC revocation endpoint is not configured")
    _validate_opaque_token(refresh_token, "refresh token")
    fields = {
        "token": refresh_token,
        "token_type_hint": "refresh_token",
        "client_id": configuration.client_id,
    }
    if configuration.client_secret is not None:
        fields["client_secret"] = configuration.client_secret
    request = urllib.request.Request(
        configuration.revocation_endpoint,
        data=urlencode(fields).encode("ascii"),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "VoiceAssistant-OIDC/1"},
        method="POST",
    )
    if opener is None:
        opener = _no_redirect_opener()
    try:
        with opener.open(request, timeout=float(configuration.timeout_seconds)) as response:
            if response.status != 200:
                raise OIDCTokenExchangeError("OIDC revocation endpoint returned an unexpected status")
            response.read(1024)
    except OIDCTokenExchangeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise OIDCTokenExchangeError("OIDC revocation endpoint could not be reached securely") from error

"""Provider-agnostic OAuth 2.0 client (Authorization Code + PKCE) for read-only
email access to Google and Microsoft.

Security mirrors the HubSpot OAuth client: bounded HTTPS token exchanges, no
redirects followed, TLS verified, responses size-capped, and sanitized errors
that never disclose tokens or the client secret. The only relaxation is that the
redirect URI may be an http loopback address (required for the desktop
installed-app flow); all token endpoints remain HTTPS.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlencode, urlsplit

import requests

_MAX_RESPONSE_BYTES = 128 * 1024
_TIMEOUT = (3.05, 20.0)
_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{8,8192}$")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class EmailOAuthError(RuntimeError):
    """Sanitized email OAuth failure (never contains tokens or secrets)."""


def generate_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def generate_state() -> str:
    return secrets.token_urlsafe(32)


def _validate_redirect(redirect_uri: str) -> None:
    parsed = urlsplit(redirect_uri) if isinstance(redirect_uri, str) else None
    if parsed is None or len(redirect_uri) > 2048 or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Redirect URI must be a plain URL without userinfo or fragment")
    is_https = parsed.scheme == "https" and bool(parsed.hostname)
    is_loopback = parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS
    if not (is_https or is_loopback):
        raise ValueError("Redirect URI must be HTTPS or an http loopback address")


class EmailOAuthClient:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scopes: tuple[str, ...],
        authorize_url: str,
        token_url: str,
        extra_auth_params: Optional[Mapping[str, str]] = None,
        session: Optional[requests.Session] = None,
        timeout: tuple[float, float] = _TIMEOUT,
    ) -> None:
        if not isinstance(client_id, str) or not client_id.strip() or len(client_id) > 256:
            raise ValueError("A valid OAuth client id is required")
        if not isinstance(client_secret, str) or len(client_secret) > 4096:
            raise ValueError("OAuth client secret is invalid")  # may be empty for public clients
        _validate_redirect(redirect_uri)
        if not scopes or len(scopes) > 32 or any(not isinstance(s, str) or not s.strip() for s in scopes):
            raise ValueError("OAuth scopes are invalid")
        for url in (authorize_url, token_url):
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError("OAuth endpoints must be HTTPS")
        self.client_id = client_id.strip()
        self._client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri
        self.scopes = tuple(dict.fromkeys(scopes))
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.extra_auth_params = dict(extra_auth_params or {})
        self._session = session or requests.Session()
        self._timeout = timeout

    def authorization_url(self, *, state: str, code_challenge: str) -> str:
        if not isinstance(state, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", state):
            raise ValueError("OAuth state must be a cryptographically random nonce")
        if not isinstance(code_challenge, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", code_challenge):
            raise ValueError("PKCE code challenge is invalid")
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        params.update(self.extra_auth_params)
        return self.authorize_url + "?" + urlencode(params)

    def exchange_code(self, *, code: str, code_verifier: str) -> Dict[str, Any]:
        if not isinstance(code, str) or not code.strip() or len(code) > 8192:
            raise ValueError("Authorization code is invalid")
        if not isinstance(code_verifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", code_verifier):
            raise ValueError("PKCE code verifier is invalid")
        form = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "code": code.strip(),
            "code_verifier": code_verifier,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        return self._post_token(form)

    def refresh(self, refresh_token: str) -> Dict[str, Any]:
        if not isinstance(refresh_token, str) or not _TOKEN_RE.fullmatch(refresh_token):
            raise ValueError("Refresh token is invalid")
        form = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": refresh_token,
            "scope": " ".join(self.scopes),
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        return self._post_token(form)

    def _post_token(self, form: Mapping[str, str]) -> Dict[str, Any]:
        response = None
        try:
            response = self._session.post(
                self.token_url,
                data=dict(form),
                headers={"accept": "application/json", "content-type": "application/x-www-form-urlencoded"},
                timeout=self._timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            )
            if 300 <= response.status_code < 400:
                raise EmailOAuthError("OAuth token endpoint returned an unexpected redirect")
            raw = response.raw.read(_MAX_RESPONSE_BYTES + 1, decode_content=True)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise EmailOAuthError("OAuth token response exceeded the size limit")
            if response.status_code != 200:
                raise EmailOAuthError("OAuth token exchange was rejected; re-check app configuration and consent")
            import json as _json
            data = _json.loads(raw.decode("utf-8", errors="strict"))
        except EmailOAuthError:
            raise
        except (requests.RequestException, ValueError, UnicodeDecodeError):
            raise EmailOAuthError("OAuth token request failed; check connectivity and app configuration") from None
        finally:
            if response is not None:
                response.close()
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
            raise EmailOAuthError("OAuth token response was malformed")
        return data

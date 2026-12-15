"""HubSpot OAuth v3 flow and encrypted, workspace-isolated credentials.

The OAuth client performs bounded HTTPS exchanges only. HubSpotCredentialStore
owns one encrypted record per workspace and requires trusted authorization on
every operation. Pending state values are single-use and short-lived.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from typing import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlencode, urlsplit

import requests

from config import BASE_DIR
from agent.storage import atomic_write_json, load_json


_OAUTH_ROOT = "https://api.hubapi.com/oauth/2026-03"
_AUTHORIZE_URL = "https://app.hubspot.com/oauth/authorize"
_TOKEN_URL = _OAUTH_ROOT + "/token"
_MAX_RESPONSE_BYTES = 64 * 1024
_TIMEOUT = (3.05, 15.0)
_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{8,8192}$")
_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_:.]{0,127}$")


class HubSpotOAuthError(RuntimeError):
    """Sanitized HubSpot OAuth or credential-store failure."""


class HubSpotOAuthClient:
    """OAuth authorization URL, authorization-code exchange, and refresh."""

    def __init__(
        self, client_id: str, client_secret: str, redirect_uri: str, *,
        allowed_scopes: tuple[str, ...],
        session: Optional[requests.Session] = None,
        timeout: tuple[float, float] = _TIMEOUT,
        max_response_bytes: int = _MAX_RESPONSE_BYTES,
    ) -> None:
        if not isinstance(client_id, str) or not client_id.strip() or len(client_id) > 256:
            raise ValueError("A valid HubSpot OAuth client ID is required")
        if not isinstance(client_secret, str) or not client_secret.strip() or len(client_secret) > 4096:
            raise ValueError("A valid HubSpot OAuth client secret is required")
        parsed_redirect = urlsplit(redirect_uri) if isinstance(redirect_uri, str) else None
        if (not isinstance(redirect_uri, str) or len(redirect_uri) > 2048
                or parsed_redirect.scheme != "https" or not parsed_redirect.hostname
                or parsed_redirect.username is not None or parsed_redirect.password is not None
                or parsed_redirect.fragment):
            raise ValueError("HubSpot OAuth redirect URI must be a valid HTTPS URL without userinfo or fragment")
        if not allowed_scopes or len(allowed_scopes) > 50 or any(
            not isinstance(scope, str) or not _SCOPE_RE.fullmatch(scope)
            for scope in allowed_scopes
        ):
            raise ValueError("HubSpot OAuth scopes are invalid")
        if (not isinstance(timeout, tuple) or len(timeout) != 2
                or any(type(v) not in (int, float) or v <= 0 or v > 60 for v in timeout)):
            raise ValueError("OAuth timeout values must be positive and at most 60 seconds")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= _MAX_RESPONSE_BYTES:
            raise ValueError("OAuth response limit must be between 1 KiB and 64 KiB")
        self.client_id = client_id.strip()
        self._client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri
        self.allowed_scopes = tuple(dict.fromkeys(allowed_scopes))
        self._session = session or requests.Session()
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes

    def authorization_url(self, *, state: str, scopes: Optional[tuple[str, ...]] = None) -> str:
        if not isinstance(state, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", state):
            raise ValueError("OAuth state must be a cryptographically random nonce")
        selected = self.allowed_scopes if scopes is None else tuple(scopes)
        if not selected or any(scope not in self.allowed_scopes for scope in selected):
            raise ValueError("Requested OAuth scopes exceed the configured allowlist")
        query = urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(selected),
            "state": state,
        })
        return _AUTHORIZE_URL + "?" + query

    def exchange_code(self, code: str) -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip() or len(code) > 4096:
            raise ValueError("HubSpot authorization code is invalid")
        return self._post_token({
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "client_secret": self._client_secret,
            "redirect_uri": self.redirect_uri,
            "code": code.strip(),
        })

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        if not isinstance(refresh_token, str) or not _TOKEN_RE.fullmatch(refresh_token):
            raise ValueError("HubSpot refresh token is invalid")
        return self._post_token({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "client_secret": self._client_secret,
            "refresh_token": refresh_token,
        })

    def _post_token(self, form: Mapping[str, str]) -> dict[str, Any]:
        response = None
        try:
            response = self._session.post(
                _TOKEN_URL,
                data=dict(form),
                headers={"accept": "application/json", "content-type": "application/x-www-form-urlencoded"},
                timeout=self._timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            )
        except requests.RequestException:
            raise HubSpotOAuthError("HubSpot OAuth request failed; check connectivity and app configuration") from None
        try:
            if 300 <= response.status_code < 400:
                raise HubSpotOAuthError("HubSpot OAuth redirect was rejected")
            if response.status_code >= 400:
                raise HubSpotOAuthError(f"HubSpot OAuth request failed with HTTP {response.status_code}")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self._max_response_bytes:
                    raise HubSpotOAuthError("HubSpot OAuth response exceeded the configured size limit")
                chunks.append(chunk)
            try:
                payload = json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise HubSpotOAuthError("HubSpot OAuth returned invalid JSON") from None
            if not isinstance(payload, dict):
                raise HubSpotOAuthError("HubSpot OAuth returned an invalid response")
            access = payload.get("access_token")
            refresh = payload.get("refresh_token")
            expires = payload.get("expires_in")
            if (not isinstance(access, str) or not _TOKEN_RE.fullmatch(access)
                    or not isinstance(refresh, str) or not _TOKEN_RE.fullmatch(refresh)
                    or type(expires) is not int or not 60 <= expires <= 365 * 24 * 3600):
                raise HubSpotOAuthError("HubSpot OAuth token response is incomplete or invalid")
            hub_id = payload.get("hub_id")
            if hub_id is not None and (type(hub_id) not in (str, int) or len(str(hub_id)) > 64):
                raise HubSpotOAuthError("HubSpot portal identifier is invalid")
            scopes = payload.get("scopes", [])
            if not isinstance(scopes, list) or len(scopes) > 100 or any(
                not isinstance(scope, str) or scope not in self.allowed_scopes for scope in scopes
            ):
                raise HubSpotOAuthError("HubSpot granted an unexpected scope set")
            return {
                "access_token": access,
                "refresh_token": refresh,
                "expires_in": expires,
                "hub_id": str(hub_id) if hub_id is not None else "",
                "scopes": scopes,
                "obtained_at": _now(),
            }
        finally:
            response.close()

    def revoke(self, refresh_token: str) -> None:
        """Revoke a refresh token using HubSpot's date-versioned endpoint."""
        if not isinstance(refresh_token, str) or not _TOKEN_RE.fullmatch(refresh_token):
            raise ValueError("HubSpot refresh token is invalid")
        response = None
        try:
            response = self._session.post(
                _OAUTH_ROOT + "/token/revoke",
                data={
                    "client_id": self.client_id,
                    "client_secret": self._client_secret,
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                },
                headers={"accept": "application/json", "content-type": "application/x-www-form-urlencoded"},
                timeout=self._timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            )
        except requests.RequestException:
            raise HubSpotOAuthError("HubSpot OAuth revocation request failed; check connectivity and app configuration") from None
        try:
            if 300 <= response.status_code < 400:
                raise HubSpotOAuthError("HubSpot OAuth revocation redirect was rejected")
            if response.status_code >= 400:
                raise HubSpotOAuthError(
                    f"HubSpot OAuth revocation failed with HTTP {response.status_code}"
                )
            total = 0
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    total += len(chunk)
                    if total > self._max_response_bytes:
                        raise HubSpotOAuthError("HubSpot OAuth revocation response exceeded the configured size limit")
        finally:
            response.close()

    def close(self) -> None:
        self._session.close()


class HubSpotCredentialStore:
    """Encrypted local OAuth state and credentials, isolated by workspace."""

    def __init__(
        self, path: Optional[Path | str] = None, *,
        authorize_workspace: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        self.path = Path(path or (Path(BASE_DIR) / "history" / "hubspot_oauth.json"))
        self._authorize_workspace = authorize_workspace
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as handle:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                acquired = False
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    elif os.name == "posix":
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    else:
                        raise HubSpotOAuthError("HubSpot credential storage requires OS file locking")
                    acquired = True
                    yield
                finally:
                    if acquired:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _authorize(self, workspace_id: str, actor_id: str, action: str) -> None:
        if (not isinstance(workspace_id, str) or not _WORKSPACE_RE.fullmatch(workspace_id)
                or not isinstance(actor_id, str) or not _WORKSPACE_RE.fullmatch(actor_id)):
            raise HubSpotOAuthError("A valid workspace and verified actor are required")
        if self._authorize_workspace is None:
            raise HubSpotOAuthError("Workspace authorization service is unavailable")
        try:
            allowed = self._authorize_workspace(workspace_id, actor_id, action)
        except Exception:
            raise HubSpotOAuthError("Workspace authorization could not be verified") from None
        if allowed is not True:
            raise HubSpotOAuthError("Actor is not authorized for this HubSpot operation")

    def _read(self) -> dict[str, Any]:
        document = load_json(
            self.path, default={"version": 1, "pending": {}, "workspaces": {}}, encrypt=True,
        )
        if (not isinstance(document, dict) or set(document) != {"version", "pending", "workspaces"}
                or document.get("version") != 1
                or not isinstance(document.get("pending"), dict)
                or not isinstance(document.get("workspaces"), dict)):
            raise HubSpotOAuthError("Encrypted HubSpot credential store is malformed")
        return document

    def _write(self, document: dict[str, Any]) -> None:
        atomic_write_json(self.path, document, indent=2, ensure_ascii=False, encrypt=True)

    def begin_install(
        self, *, workspace_id: str, actor_id: str, oauth: HubSpotOAuthClient,
        scopes: Optional[tuple[str, ...]] = None,
    ) -> str:
        self._authorize(workspace_id, actor_id, "crm.hubspot.connect")
        state = secrets.token_urlsafe(32)
        with self._guard():
            doc = self._read()
            now = datetime.now(timezone.utc)
            doc["pending"] = {
                key: item for key, item in doc["pending"].items()
                if _parse_time(item.get("expires_at", "")) > now
            }
            doc["pending"][state] = {
                "workspace_id": workspace_id, "actor_id": actor_id,
                "redirect_uri": oauth.redirect_uri,
                "expires_at": (now + timedelta(minutes=10)).isoformat(),
            }
            self._write(doc)
        return oauth.authorization_url(state=state, scopes=scopes)

    def complete_install(
        self, *, workspace_id: str, actor_id: str, state: str, code: str,
        oauth: HubSpotOAuthClient,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.hubspot.connect")
        if not isinstance(state, str) or len(state) > 128:
            raise HubSpotOAuthError("OAuth state is invalid or expired")
        with self._guard():
            doc = self._read()
            pending = doc["pending"].pop(state, None)
            self._write(doc)
        if (not isinstance(pending, dict) or pending.get("workspace_id") != workspace_id
                or pending.get("actor_id") != actor_id
                or pending.get("redirect_uri") != oauth.redirect_uri
                or _parse_time(pending.get("expires_at", "")) <= datetime.now(timezone.utc)):
            raise HubSpotOAuthError("OAuth state is invalid, expired, or does not match this workspace")
        tokens = oauth.exchange_code(code)
        self._authorize(workspace_id, actor_id, "crm.hubspot.connect")
        with self._guard():
            doc = self._read()
            doc["workspaces"][workspace_id] = tokens
            self._write(doc)
        return _public_metadata(tokens)

    def get_valid_tokens(
        self, *, workspace_id: str, actor_id: str, oauth: HubSpotOAuthClient,
        refresh_margin_seconds: int = 90,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.hubspot.read")
        if type(refresh_margin_seconds) is not int or not 0 <= refresh_margin_seconds <= 600:
            raise ValueError("Refresh margin must be between 0 and 600 seconds")
        with self._guard():
            doc = self._read()
            tokens = doc["workspaces"].get(workspace_id)
            if not isinstance(tokens, dict):
                raise HubSpotOAuthError("This workspace has no connected HubSpot account")
            expiry = _parse_time(tokens.get("obtained_at", "")) + timedelta(seconds=tokens["expires_in"])
            if expiry > datetime.now(timezone.utc) + timedelta(seconds=refresh_margin_seconds):
                return dict(tokens)
            refreshed = oauth.refresh(tokens["refresh_token"])
            self._authorize(workspace_id, actor_id, "crm.hubspot.read")
            doc["workspaces"][workspace_id] = refreshed
            self._write(doc)
            return dict(refreshed)

    def disconnect(
        self, *, workspace_id: str, actor_id: str, oauth: HubSpotOAuthClient,
    ) -> None:
        """Revoke the remote refresh token before deleting local credentials.

        If remote revocation fails, encrypted local credentials are retained so
        the caller can retry; a failed disconnect never silently degrades to a
        local-only token deletion.
        """
        self._authorize(workspace_id, actor_id, "crm.hubspot.disconnect")
        with self._guard():
            doc = self._read()
            tokens = doc["workspaces"].get(workspace_id)
            if not isinstance(tokens, dict):
                return
            refresh_token = tokens.get("refresh_token")
            if not isinstance(refresh_token, str) or not _TOKEN_RE.fullmatch(refresh_token):
                raise HubSpotOAuthError("Stored HubSpot refresh token is invalid")
            oauth.revoke(refresh_token)
            self._authorize(workspace_id, actor_id, "crm.hubspot.disconnect")
            # Re-read under the same cross-process lock before removing the
            # workspace record, so no concurrent refresh can be overwritten.
            doc = self._read()
            current = doc["workspaces"].get(workspace_id)
            if not isinstance(current, dict) or current.get("refresh_token") != refresh_token:
                raise HubSpotOAuthError("HubSpot credentials changed during disconnect; retry the operation")
            doc["workspaces"].pop(workspace_id, None)
            self._write(doc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _public_metadata(tokens: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "hub_id": tokens.get("hub_id", ""),
        "scopes": list(tokens.get("scopes", [])),
        "expires_at": (
            datetime.fromisoformat(tokens["obtained_at"]) +
            timedelta(seconds=tokens["expires_in"])
        ).isoformat(),
    }

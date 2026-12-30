"""OIDC refresh-token rotation, provider revocation, and session renewal regressions."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mobile_api import oidc_browser
from security.oidc_login import OIDCLoginConfiguration, OIDCLoginTransactionStore
from security.oidc_refresh import (
    OIDCReauthenticationRequired,
    refresh_browser_session,
    revoke_browser_session,
)
from security.oidc_sessions import (
    OIDCSessionError,
    OIDCSessionReuseError,
    OIDCSessionStore,
)
from security.oidc_token_exchange import (
    OIDCTokenEndpointConfiguration,
    OIDCTokenExchangeError,
    refresh_access_token,
    revoke_refresh_token,
)

ISSUER = "https://id.example.test/realms/voiceassistant"
TOKEN_ENDPOINT = ISSUER + "/protocol/openid-connect/token"
REVOCATION_ENDPOINT = ISSUER + "/protocol/openid-connect/revoke"
REDIRECT = "https://app.example.test/identity/callback"


# --------------------------------------------------------------------------- #
# HTTP stubs (mirroring tests/test_oidc_token_exchange.py conventions)
# --------------------------------------------------------------------------- #
class _Response:
    def __init__(self, payload, status=200, content_type="application/json"):
        self.payload = payload
        self.status = status
        self.headers = {"Content-Type": content_type}
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False
    def read(self, limit):
        return self.payload[:limit]


class _Opener:
    def __init__(self, payload, status=200, content_type="application/json"):
        self.payload = payload
        self.status = status
        self.content_type = content_type
        self.request = None
    def open(self, request, timeout):
        self.request = request
        return _Response(self.payload, self.status, self.content_type)


def _token_config(**overrides):
    values = {
        "issuer": ISSUER,
        "token_endpoint": TOKEN_ENDPOINT,
        "client_id": "voiceassistant-web",
        "redirect_uri": REDIRECT,
    }
    values.update(overrides)
    return OIDCTokenEndpointConfiguration(**values)


# --------------------------------------------------------------------------- #
# refresh_access_token
# --------------------------------------------------------------------------- #
def test_refresh_posts_refresh_grant_and_returns_rotated_tokens():
    opener = _Opener(json.dumps({
        "access_token": "new-access", "refresh_token": "rotated-refresh",
        "token_type": "Bearer", "expires_in": 300,
    }).encode())
    result = refresh_access_token(
        _token_config(client_secret="client-secret"),
        refresh_token="current-refresh", opener=opener,
    )
    assert result.access_token == "new-access"
    assert result.refresh_token == "rotated-refresh"
    assert result.id_token is None
    fields = parse_qs(opener.request.data.decode())
    assert fields["grant_type"] == ["refresh_token"]
    assert fields["refresh_token"] == ["current-refresh"]
    assert fields["client_secret"] == ["client-secret"]
    assert opener.request.get_method() == "POST"


def test_refresh_allows_non_rotating_provider_without_new_refresh():
    opener = _Opener(json.dumps({
        "access_token": "new-access", "token_type": "Bearer", "expires_in": 300,
    }).encode())
    result = refresh_access_token(_token_config(), refresh_token="current-refresh", opener=opener)
    assert result.refresh_token is None
    assert result.access_token == "new-access"


@pytest.mark.parametrize("payload", [
    {"access_token": "a", "token_type": "Bearer", "refresh_token": "x" * 17000},
    {"access_token": "a", "token_type": "mac"},
    {"access_token": "a", "token_type": "Bearer", "expires_in": True},
    {"id_token": "", "access_token": "a", "token_type": "Bearer"},
])
def test_refresh_rejects_invalid_responses(payload):
    opener = _Opener(json.dumps(payload).encode())
    with pytest.raises(OIDCTokenExchangeError):
        refresh_access_token(_token_config(), refresh_token="current-refresh", opener=opener)


def test_refresh_rejects_invalid_refresh_token_input():
    with pytest.raises(OIDCTokenExchangeError):
        refresh_access_token(_token_config(), refresh_token="bad\ntoken", opener=_Opener(b"{}"))


def test_refresh_rejects_non_success_status():
    opener = _Opener(b'{"error":"invalid_grant"}', status=400)
    with pytest.raises(OIDCTokenExchangeError):
        refresh_access_token(_token_config(), refresh_token="current-refresh", opener=opener)


# --------------------------------------------------------------------------- #
# revoke_refresh_token + revocation endpoint configuration
# --------------------------------------------------------------------------- #
def test_revoke_posts_token_hint_and_requires_endpoint():
    opener = _Opener(b"")
    revoke_refresh_token(
        _token_config(revocation_endpoint=REVOCATION_ENDPOINT, client_secret="s"),
        refresh_token="dead-refresh", opener=opener,
    )
    fields = parse_qs(opener.request.data.decode())
    assert fields["token"] == ["dead-refresh"]
    assert fields["token_type_hint"] == ["refresh_token"]
    assert fields["client_secret"] == ["s"]


def test_revoke_without_configured_endpoint_is_rejected():
    with pytest.raises(OIDCTokenExchangeError):
        revoke_refresh_token(_token_config(), refresh_token="dead-refresh", opener=_Opener(b""))


def test_revoke_non_200_is_a_failure():
    opener = _Opener(b"", status=503)
    with pytest.raises(OIDCTokenExchangeError):
        revoke_refresh_token(
            _token_config(revocation_endpoint=REVOCATION_ENDPOINT),
            refresh_token="dead-refresh", opener=opener,
        )


@pytest.mark.parametrize("endpoint", [
    "https://attacker.example/revoke",          # wrong origin
    "http://id.example.test/revoke",            # not HTTPS
    ISSUER + "/revoke?x=1",                      # query not allowed
])
def test_revocation_endpoint_must_be_https_and_issuer_origin(endpoint):
    with pytest.raises(ValueError):
        _token_config(revocation_endpoint=endpoint)


# --------------------------------------------------------------------------- #
# OIDCSessionStore.rotate_refresh_token
# --------------------------------------------------------------------------- #
def _store(tmp_path, monkeypatch, clock=lambda: 1000):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY",
                       base64.urlsafe_b64encode(b"S" * 32).decode())
    path = tmp_path / "history" / "oidc_sessions.json"
    return OIDCSessionStore(path, clock=clock), path


def test_rotation_slides_expiry_and_swaps_token(tmp_path, monkeypatch):
    now = [1000]
    store, _ = _store(tmp_path, monkeypatch, clock=lambda: now[0])
    cookie, session = store.create_session(
        issuer=ISSUER, subject="user-1", refresh_token="r0", lifetime_seconds=3600,
    )
    now[0] = 2000
    rotated = store.rotate_refresh_token(
        cookie, expected_refresh_token="r0", new_refresh_token="r1", extend_seconds=3600,
    )
    assert rotated.refresh_token == "r1"
    assert rotated.expires_at == 2000 + 3600
    assert store.get_session(cookie).refresh_token == "r1"


def test_rotation_is_capped_at_absolute_session_lifetime(tmp_path, monkeypatch):
    now = [1000]
    store, _ = _store(tmp_path, monkeypatch, clock=lambda: now[0])
    cookie, _ = store.create_session(
        issuer=ISSUER, subject="user-1", refresh_token="r0", lifetime_seconds=3600,
    )
    now[0] = 2000
    rotated = store.rotate_refresh_token(
        cookie, expected_refresh_token="r0", new_refresh_token="r1",
        extend_seconds=12 * 60 * 60,
    )
    # created_at (1000) + 12h absolute cap, not now (2000) + 12h.
    assert rotated.expires_at == 1000 + 12 * 60 * 60


def test_rotation_with_stale_token_revokes_and_raises(tmp_path, monkeypatch):
    store, _ = _store(tmp_path, monkeypatch)
    cookie, _ = store.create_session(
        issuer=ISSUER, subject="user-1", refresh_token="r0", lifetime_seconds=3600,
    )
    store.rotate_refresh_token(
        cookie, expected_refresh_token="r0", new_refresh_token="r1", extend_seconds=3600,
    )
    with pytest.raises(OIDCSessionReuseError):
        store.rotate_refresh_token(
            cookie, expected_refresh_token="r0", new_refresh_token="r2", extend_seconds=3600,
        )
    # Reuse detection is fail-closed: the session is gone.
    assert store.get_session(cookie) is None


def test_rotation_returns_none_for_missing_or_expired_session(tmp_path, monkeypatch):
    now = [1000]
    store, _ = _store(tmp_path, monkeypatch, clock=lambda: now[0])
    cookie, _ = store.create_session(
        issuer=ISSUER, subject="user-1", refresh_token="r0", lifetime_seconds=60,
    )
    now[0] = 2000
    assert store.rotate_refresh_token(
        cookie, expected_refresh_token="r0", new_refresh_token="r1", extend_seconds=3600,
    ) is None


# --------------------------------------------------------------------------- #
# refresh_browser_session / revoke_browser_session services
# --------------------------------------------------------------------------- #
class _FakeStore:
    def __init__(self, session):
        self._session = session
        self.revoked = []
        self.rotate_calls = []
        self.rotate_result = None
        self.rotate_error = None
    def get_session(self, session_id):
        return self._session
    def revoke_session(self, session_id):
        self.revoked.append(session_id)
        self._session = None
        return True
    def rotate_refresh_token(self, session_id, *, expected_refresh_token, new_refresh_token, extend_seconds):
        self.rotate_calls.append((expected_refresh_token, new_refresh_token))
        if self.rotate_error is not None:
            raise self.rotate_error
        return self.rotate_result


def _session(refresh_token="r0"):
    return SimpleNamespace(
        issuer=ISSUER, subject="user-1", email=None, display_name=None,
        refresh_token=refresh_token, created_at=1000, expires_at=4600,
    )


def test_service_refresh_rotates_stored_token():
    store = _FakeStore(_session("r0"))
    store.rotate_result = SimpleNamespace(
        issuer=ISSUER, subject="user-1", email=None, display_name=None,
        refresh_token="r1", created_at=1000, expires_at=5000,
    )
    opener = _Opener(json.dumps({
        "access_token": "a", "refresh_token": "r1", "token_type": "Bearer", "expires_in": 300,
    }).encode())
    result = refresh_browser_session(
        store, _token_config(), session_id="S" * 48, opener=opener,
    )
    assert result.refresh_token == "r1"
    assert store.rotate_calls == [("r0", "r1")]
    assert store.revoked == []


def test_service_refresh_revokes_when_provider_refuses():
    store = _FakeStore(_session("r0"))
    opener = _Opener(b'{"error":"invalid_grant"}', status=400)
    with pytest.raises(OIDCReauthenticationRequired):
        refresh_browser_session(store, _token_config(), session_id="S" * 48, opener=opener)
    assert store.revoked == ["S" * 48]


def test_service_refresh_maps_reuse_to_reauthentication():
    store = _FakeStore(_session("r0"))
    store.rotate_error = OIDCSessionReuseError("reuse")
    opener = _Opener(json.dumps({
        "access_token": "a", "refresh_token": "r1", "token_type": "Bearer", "expires_in": 300,
    }).encode())
    with pytest.raises(OIDCReauthenticationRequired):
        refresh_browser_session(store, _token_config(), session_id="S" * 48, opener=opener)


def test_service_refresh_requires_a_stored_refresh_token():
    store = _FakeStore(_session(refresh_token=None))
    with pytest.raises(OIDCReauthenticationRequired):
        refresh_browser_session(store, _token_config(), session_id="S" * 48, opener=_Opener(b"{}"))
    assert store.rotate_calls == []


def test_service_refresh_keeps_token_for_non_rotating_provider():
    store = _FakeStore(_session("r0"))
    store.rotate_result = _session("r0")
    opener = _Opener(json.dumps({
        "access_token": "a", "token_type": "Bearer", "expires_in": 300,
    }).encode())
    refresh_browser_session(store, _token_config(), session_id="S" * 48, opener=opener)
    assert store.rotate_calls == [("r0", "r0")]


def test_service_revoke_calls_provider_then_local_when_configured():
    store = _FakeStore(_session("r0"))
    opener = _Opener(b"")
    assert revoke_browser_session(
        store, _token_config(revocation_endpoint=REVOCATION_ENDPOINT),
        session_id="S" * 48, opener=opener,
    ) is True
    assert store.revoked == ["S" * 48]
    assert parse_qs(opener.request.data.decode())["token"] == ["r0"]


def test_service_revoke_keeps_local_session_when_provider_fails():
    store = _FakeStore(_session("r0"))
    opener = _Opener(b"", status=500)
    with pytest.raises(OIDCTokenExchangeError):
        revoke_browser_session(
            store, _token_config(revocation_endpoint=REVOCATION_ENDPOINT),
            session_id="S" * 48, opener=opener,
        )
    assert store.revoked == []


# --------------------------------------------------------------------------- #
# Route: POST /identity/refresh
# --------------------------------------------------------------------------- #
def _browser_settings():
    login = OIDCLoginConfiguration(
        issuer=ISSUER,
        authorization_endpoint=ISSUER + "/protocol/openid-connect/auth",
        client_id="voiceassistant-web",
        redirect_uri=REDIRECT,
    )
    token = OIDCTokenEndpointConfiguration(
        issuer=ISSUER, token_endpoint=TOKEN_ENDPOINT,
        client_id="voiceassistant-web", redirect_uri=REDIRECT,
    )
    return oidc_browser.OIDCBrowserSettings(login, token, ISSUER + "/protocol/openid-connect/certs")


def _route_client(monkeypatch, refresh_impl):
    monkeypatch.setattr(oidc_browser, "_settings", _browser_settings)
    monkeypatch.setattr(oidc_browser, "transactions", OIDCLoginTransactionStore())
    monkeypatch.setattr(oidc_browser, "_session_store", lambda: object())
    monkeypatch.setattr(oidc_browser, "refresh_browser_session", refresh_impl)
    app = FastAPI()
    app.include_router(oidc_browser.create_oidc_browser_router())
    return TestClient(app, base_url="https://app.example.test")


def test_refresh_route_renews_session_and_resets_cookie(monkeypatch):
    renewed = SimpleNamespace(
        issuer=ISSUER, subject="stable-subject",
        email="verified@example.test", display_name="Verified User",
    )
    client = _route_client(monkeypatch, lambda *a, **k: renewed)
    client.cookies.set("va_oidc_session", "S" * 48, path="/identity")
    response = client.post("/identity/refresh", headers={"Origin": "https://app.example.test"})
    assert response.status_code == 200
    assert response.json()["actor"]["subject"] == "stable-subject"
    assert "refresh" not in response.text.lower() or "authenticated" in response.text
    cookie = next(c for c in response.headers.get_list("set-cookie") if "va_oidc_session=" in c)
    assert "secure" in cookie.lower() and "httponly" in cookie.lower()


def test_refresh_route_rejects_cross_origin(monkeypatch):
    client = _route_client(monkeypatch, lambda *a, **k: None)
    client.cookies.set("va_oidc_session", "S" * 48, path="/identity")
    response = client.post("/identity/refresh", headers={"Origin": "https://attacker.example"})
    assert response.status_code == 403


def test_refresh_route_requires_session_cookie(monkeypatch):
    client = _route_client(monkeypatch, lambda *a, **k: None)
    response = client.post("/identity/refresh", headers={"Origin": "https://app.example.test"})
    assert response.status_code == 401


def test_refresh_route_clears_cookie_on_reauthentication(monkeypatch):
    def _raise(*_a, **_k):
        raise OIDCReauthenticationRequired("expired")
    client = _route_client(monkeypatch, _raise)
    client.cookies.set("va_oidc_session", "S" * 48, path="/identity")
    response = client.post("/identity/refresh", headers={"Origin": "https://app.example.test"})
    assert response.status_code == 401
    assert response.json()["authenticated"] is False
    cookie = next(c for c in response.headers.get_list("set-cookie") if "va_oidc_session=" in c)
    assert "max-age=0" in cookie.lower() or 'va_oidc_session="";' in cookie.lower() or "expires=" in cookie.lower()

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mobile_api import oidc_browser
from security.oidc_login import OIDCLoginConfiguration, OIDCLoginTransactionStore
from security.oidc_token_exchange import OIDCTokenEndpointConfiguration, OIDCTokenResponse

ISSUER = "https://id.example.test/realms/voiceassistant"
REDIRECT = "https://app.example.test/identity/callback"


def _settings():
    login = OIDCLoginConfiguration(
        issuer=ISSUER,
        authorization_endpoint=ISSUER + "/protocol/openid-connect/auth",
        client_id="voiceassistant-web",
        redirect_uri=REDIRECT,
    )
    token = OIDCTokenEndpointConfiguration(
        issuer=ISSUER,
        token_endpoint=ISSUER + "/protocol/openid-connect/token",
        client_id="voiceassistant-web",
        redirect_uri=REDIRECT,
    )
    return oidc_browser.OIDCBrowserSettings(login, token, ISSUER + "/protocol/openid-connect/certs")


class _Sessions:
    def __init__(self):
        self.records = {}
        self.revoked = []
    def create_session(self, **kwargs):
        session_id = "S" * 48
        session = SimpleNamespace(**{
            "issuer": kwargs["issuer"], "subject": kwargs["subject"],
            "email": kwargs["email"], "display_name": kwargs["display_name"],
            "refresh_token": kwargs["refresh_token"],
            "created_at": 1000, "expires_at": 1000 + kwargs["lifetime_seconds"],
        })
        self.records[session_id] = session
        return session_id, session
    def get_session(self, session_id):
        return self.records.get(session_id)
    def revoke_session(self, session_id):
        self.revoked.append(session_id)
        return self.records.pop(session_id, None) is not None


def _client(monkeypatch):
    monkeypatch.setattr(oidc_browser, "_settings", _settings)
    monkeypatch.setattr(oidc_browser, "transactions", OIDCLoginTransactionStore())
    sessions = _Sessions()
    monkeypatch.setattr(oidc_browser, "_session_store", lambda: sessions)
    actor = SimpleNamespace(
        issuer=ISSUER, subject="stable-subject",
        email="verified@example.test", display_name="Verified User",
    )
    tokens = OIDCTokenResponse(
        id_token="signed-id-token", access_token="access-secret",
        refresh_token="refresh-secret", expires_in=300,
    )
    monkeypatch.setattr(oidc_browser, "_complete_login", lambda _settings, _callback: (tokens, actor))
    app = FastAPI()
    app.include_router(oidc_browser.create_oidc_browser_router())
    return TestClient(app, base_url="https://app.example.test"), sessions


def test_login_redirect_sets_short_lived_secure_flow_cookie(monkeypatch):
    client, _sessions = _client(monkeypatch)
    response = client.get("/identity/login", follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert "max-age=300" in cookie
    assert response.headers["cache-control"] == "no-store, private"


def test_callback_requires_browser_binding_and_does_not_issue_session(monkeypatch):
    client, sessions = _client(monkeypatch)
    login = client.get("/identity/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    client.cookies.clear()
    response = client.get("/identity/callback", params={"state": state, "code": "code"})
    assert response.status_code == 400
    assert response.json()["authenticated"] is False
    assert sessions.records == {}


def test_callback_issues_opaque_cookie_and_never_returns_tokens(monkeypatch):
    client, sessions = _client(monkeypatch)
    login = client.get("/identity/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    response = client.get("/identity/callback", params={"state": state, "code": "one-time-code"})
    assert response.status_code == 200
    assert response.json() == {
        "authenticated": True,
        "actor": {
            "issuer": ISSUER, "subject": "stable-subject",
            "email": "verified@example.test", "display_name": "Verified User",
        },
    }
    assert "access-secret" not in response.text and "refresh-secret" not in response.text
    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(value for value in cookies if "va_oidc_session=" in value)
    assert "secure" in session_cookie.lower()
    assert "httponly" in session_cookie.lower()
    assert "samesite=lax" in session_cookie.lower()
    assert len(sessions.records) == 1


def test_session_endpoint_returns_identity_only_and_logout_revokes(monkeypatch):
    client, sessions = _client(monkeypatch)
    login = client.get("/identity/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    callback = client.get("/identity/callback", params={"state": state, "code": "code"})
    assert callback.status_code == 200
    session = client.get("/identity/session")
    assert session.status_code == 200
    assert session.json()["actor"]["subject"] == "stable-subject"
    assert "refresh_token" not in session.text and "refresh-secret" not in session.text
    logout = client.post("/identity/logout", headers={"Origin": "https://app.example.test"})
    assert logout.status_code == 200
    assert logout.json()["revoked"] is True
    assert len(sessions.revoked) == 1
    assert client.get("/identity/session").status_code == 401


def test_logout_rejects_cross_origin_and_missing_origin(monkeypatch):
    client, sessions = _client(monkeypatch)
    login = client.get("/identity/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    client.get("/identity/callback", params={"state": state, "code": "code"})
    response = client.post("/identity/logout", headers={"Origin": "https://attacker.example"})
    assert response.status_code == 403
    assert sessions.revoked == []
    response = client.post("/identity/logout")
    assert response.status_code == 403
    assert sessions.revoked == []


def test_callback_duplicate_parameters_are_rejected(monkeypatch):
    client, _sessions = _client(monkeypatch)
    login = client.get("/identity/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    response = client.get(
        "/identity/callback",
        params=[("state", state), ("state", state), ("code", "code")],
    )
    assert response.status_code == 400

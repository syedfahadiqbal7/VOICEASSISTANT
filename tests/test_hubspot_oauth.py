"""HubSpot OAuth v3 and encrypted workspace credential-store tests."""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from agent.data_protection import is_encrypted_bytes
from agent.hubspot_oauth import (
    HubSpotCredentialStore,
    HubSpotOAuthClient,
    HubSpotOAuthError,
)


class FakeResponse:
    def __init__(self, payload, *, status=200, chunks=None):
        self.status_code = status
        self._chunks = chunks if chunks is not None else [json.dumps(payload).encode()]
        self.closed = False

    def iter_content(self, chunk_size=8192):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.calls = []
        self.closed = False

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def _tokens(access="access-token-123456", refresh="refresh-token-123456", expires=3600):
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": expires,
        "hub_id": 12345,
        "scopes": ["crm.objects.contacts.read", "crm.objects.contacts.write"],
    }


def _oauth(session=None):
    return HubSpotOAuthClient(
        "client-id", "client-secret", "https://app.example.com/oauth/callback",
        allowed_scopes=("crm.objects.contacts.read", "crm.objects.contacts.write"),
        session=session or FakeSession([FakeResponse(_tokens())]),
    )


def _store(path, monkeypatch, grants=None):
    path = path / "credentials.json" if path.is_dir() else path
    monkeypatch.setenv(
        "VOICEASSISTANT_DATA_KEY",
        base64.urlsafe_b64encode(b"H" * 32).decode("ascii"),
    )
    allowed = grants if grants is not None else {
        ("workspace-a", "actor-a"), ("workspace-b", "actor-b"),
    }
    return HubSpotCredentialStore(
        path,
        authorize_workspace=lambda workspace, actor, action:
            (workspace, actor) in allowed and action.startswith("crm.hubspot."),
    )


def test_authorization_url_uses_random_state_and_scope_allowlist():
    oauth = _oauth()
    url = oauth.authorization_url(state="A" * 43)
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "app.hubspot.com"
    assert parsed.path == "/oauth/authorize"
    assert query["client_id"] == ["client-id"]
    assert query["redirect_uri"] == ["https://app.example.com/oauth/callback"]
    assert query["state"] == ["A" * 43]
    assert query["scope"] == ["crm.objects.contacts.read crm.objects.contacts.write"]
    with pytest.raises(ValueError):
        oauth.authorization_url(state="short")
    with pytest.raises(ValueError, match="allowlist"):
        oauth.authorization_url(state="A" * 43, scopes=("crm.objects.contacts.read", "unexpected"))


@pytest.mark.parametrize("redirect", [
    "http://app.example.com/callback",
    "https://user:pass@app.example.com/callback",
    "https://app.example.com/callback#fragment",
    "https:///missing-host",
])
def test_redirect_uri_must_be_safe_https(redirect):
    with pytest.raises(ValueError, match="redirect URI"):
        HubSpotOAuthClient(
            "id", "secret", redirect,
            allowed_scopes=("crm.objects.contacts.read",),
        )


def test_code_exchange_uses_date_versioned_endpoint_and_form_body():
    response = FakeResponse(_tokens())
    session = FakeSession([response])
    oauth = _oauth(session)
    result = oauth.exchange_code("one-time-code")

    args, kwargs = session.calls[0]
    assert args == ("https://api.hubapi.com/oauth/2026-03/token",)
    assert kwargs["data"] == {
        "grant_type": "authorization_code",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "redirect_uri": "https://app.example.com/oauth/callback",
        "code": "one-time-code",
    }
    assert kwargs["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert kwargs["allow_redirects"] is False
    assert kwargs["verify"] is True
    assert kwargs["stream"] is True
    assert result["hub_id"] == "12345"
    assert response.closed


def test_refresh_uses_form_body_and_returns_rotated_refresh_token():
    session = FakeSession([FakeResponse(_tokens(access="new-access-token-123", refresh="rotated-refresh-token-123"))])
    result = _oauth(session).refresh("old-refresh-token-123")
    assert session.calls[0][1]["data"] == {
        "grant_type": "refresh_token",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "refresh_token": "old-refresh-token-123",
    }
    assert result["refresh_token"] == "rotated-refresh-token-123"


def test_oauth_rejects_redirect_http_errors_invalid_json_and_oversized_response():
    for response in (
        FakeResponse({}, status=302),
        FakeResponse({}, status=401),
        FakeResponse({}, chunks=[b"not-json"]),
        FakeResponse({}, chunks=[b"x" * 70000]),
    ):
        oauth = _oauth(FakeSession([response]))
        with pytest.raises(HubSpotOAuthError):
            oauth.exchange_code("one-time-code")
        assert response.closed


def test_network_error_is_sanitized():
    oauth = _oauth(FakeSession(error=requests.ConnectionError("client-secret")))
    with pytest.raises(HubSpotOAuthError) as error:
        oauth.exchange_code("one-time-code")
    assert "client-secret" not in str(error.value)


def test_workspace_install_state_is_single_use_and_credentials_are_encrypted(tmp_path, monkeypatch):
    path = tmp_path / "history" / "hubspot_oauth.json"
    store = _store(path, monkeypatch)
    oauth_session = FakeSession([FakeResponse(_tokens())])
    oauth = _oauth(oauth_session)

    url = store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth)
    state = parse_qs(urlsplit(url).query)["state"][0]
    metadata = store.complete_install(
        workspace_id="workspace-a", actor_id="actor-a", state=state,
        code="one-time-code", oauth=oauth,
    )
    assert metadata["hub_id"] == "12345"
    assert metadata["scopes"] == _tokens()["scopes"]
    assert is_encrypted_bytes(path.read_bytes())
    raw = path.read_bytes()
    assert b"access-token-123456" not in raw
    assert b"refresh-token-123456" not in raw

    credentials = store.get_valid_tokens(
        workspace_id="workspace-a", actor_id="actor-a", oauth=oauth,
    )
    assert credentials["access_token"] == "access-token-123456"
    with pytest.raises(HubSpotOAuthError, match="state"):
        store.complete_install(
            workspace_id="workspace-a", actor_id="actor-a", state=state,
            code="replay-code", oauth=oauth,
        )
    assert len(oauth_session.calls) == 1


def test_state_cannot_be_used_by_another_workspace_or_actor(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    oauth = _oauth()
    url = store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth)
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(HubSpotOAuthError, match="state"):
        store.complete_install(
            workspace_id="workspace-b", actor_id="actor-b", state=state,
            code="code", oauth=oauth,
        )
    assert not store.path.exists() or b"access-token" not in store.path.read_bytes()


def test_authorization_is_mandatory_for_every_credential_operation(tmp_path, monkeypatch):
    store = HubSpotCredentialStore(
        tmp_path / "credentials.json",
        authorize_workspace=lambda workspace, actor, action: False,
    )
    oauth = _oauth()
    with pytest.raises(HubSpotOAuthError, match="not authorized"):
        store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth)
    with pytest.raises(HubSpotOAuthError, match="not authorized"):
        store.get_valid_tokens(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth)
    with pytest.raises(HubSpotOAuthError, match="not authorized"):
        store.disconnect(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth)


def test_workspace_tokens_are_isolated_and_disconnect_is_scoped(tmp_path, monkeypatch):
    store = _store(tmp_path / "credentials.json", monkeypatch)
    session_a = FakeSession([FakeResponse(_tokens(access="workspace-a-access-123")), FakeResponse({})])
    session_b = FakeSession([FakeResponse(_tokens(access="workspace-b-access-123")), FakeResponse({})])
    oauth_a = _oauth(session_a)
    oauth_b = _oauth(session_b)
    for workspace, actor, oauth in (
        ("workspace-a", "actor-a", oauth_a),
        ("workspace-b", "actor-b", oauth_b),
    ):
        url = store.begin_install(workspace_id=workspace, actor_id=actor, oauth=oauth)
        state = parse_qs(urlsplit(url).query)["state"][0]
        store.complete_install(
            workspace_id=workspace, actor_id=actor, state=state,
            code="one-time-code", oauth=oauth,
        )
    assert store.get_valid_tokens(
        workspace_id="workspace-a", actor_id="actor-a", oauth=oauth_a,
    )["access_token"] == "workspace-a-access-123"
    assert store.get_valid_tokens(
        workspace_id="workspace-b", actor_id="actor-b", oauth=oauth_b,
    )["access_token"] == "workspace-b-access-123"
    store.disconnect(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth_a)
    assert session_a.calls[-1][0] == ("https://api.hubapi.com/oauth/2026-03/token/revoke",)
    assert session_a.calls[-1][1]["data"]["token"] == "refresh-token-123456"
    assert session_a.calls[-1][1]["data"]["token_type_hint"] == "refresh_token"
    with pytest.raises(HubSpotOAuthError, match="no connected"):
        store.get_valid_tokens(workspace_id="workspace-a", actor_id="actor-a", oauth=oauth_a)
    assert store.get_valid_tokens(
        workspace_id="workspace-b", actor_id="actor-b", oauth=oauth_b,
    )["access_token"] == "workspace-b-access-123"


def test_expired_access_token_refreshes_and_persists_rotated_refresh_token(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    store = _store(path, monkeypatch)
    install_session = FakeSession([FakeResponse(_tokens(expires=60))])
    install_oauth = _oauth(install_session)
    url = store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=install_oauth)
    state = parse_qs(urlsplit(url).query)["state"][0]
    store.complete_install(
        workspace_id="workspace-a", actor_id="actor-a", state=state,
        code="one-time-code", oauth=install_oauth,
    )

    refresh_session = FakeSession([
        FakeResponse(_tokens(access="refreshed-access-token-123", refresh="rotated-refresh-token-123")),
    ])
    refresh_oauth = _oauth(refresh_session)
    refreshed = store.get_valid_tokens(
        workspace_id="workspace-a", actor_id="actor-a", oauth=refresh_oauth,
    )
    assert refreshed["access_token"] == "refreshed-access-token-123"
    assert refreshed["refresh_token"] == "rotated-refresh-token-123"
    assert refresh_session.calls[0][1]["data"]["refresh_token"] == "refresh-token-123456"


def test_corrupt_encrypted_store_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    store = _store(path, monkeypatch)
    store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=_oauth())
    path.write_bytes(b"VAENC2-corrupt")
    with pytest.raises(Exception):
        store.get_valid_tokens(workspace_id="workspace-a", actor_id="actor-a", oauth=_oauth())


def test_revoke_uses_date_versioned_endpoint_form_body_and_closes_response():
    response = FakeResponse({})
    session = FakeSession([response])
    oauth = _oauth(session)
    oauth.revoke("refresh-token-123456")
    args, kwargs = session.calls[0]
    assert args == ("https://api.hubapi.com/oauth/2026-03/token/revoke",)
    assert kwargs["data"] == {
        "client_id": "client-id",
        "client_secret": "client-secret",
        "token": "refresh-token-123456",
        "token_type_hint": "refresh_token",
    }
    assert kwargs["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert kwargs["allow_redirects"] is False
    assert kwargs["verify"] is True
    assert response.closed


def test_revoke_failure_is_sanitized_and_does_not_delete_local_credentials(tmp_path, monkeypatch):
    store = _store(tmp_path / "credentials.json", monkeypatch)
    install_oauth = _oauth()
    url = store.begin_install(workspace_id="workspace-a", actor_id="actor-a", oauth=install_oauth)
    state = parse_qs(urlsplit(url).query)["state"][0]
    store.complete_install(
        workspace_id="workspace-a", actor_id="actor-a", state=state,
        code="one-time-code", oauth=install_oauth,
    )
    revoke_session = FakeSession([FakeResponse({}, status=503)])
    revoke_oauth = _oauth(revoke_session)
    with pytest.raises(HubSpotOAuthError, match="HTTP 503"):
        store.disconnect(
            workspace_id="workspace-a", actor_id="actor-a", oauth=revoke_oauth,
        )
    assert store.get_valid_tokens(
        workspace_id="workspace-a", actor_id="actor-a", oauth=install_oauth,
    )["access_token"] == "access-token-123456"
    assert revoke_session.calls[0][0] == (
        "https://api.hubapi.com/oauth/2026-03/token/revoke",
    )

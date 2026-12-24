"""Workspace RBAC dependency and /identity/workspaces route regressions."""
from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from mobile_api import workspace_rbac
from security.workspace_authorization import WorkspaceAuthorizationStore

ISSUER = "https://id.example.test/realms/voiceassistant"


def _seeded_store(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY",
                       base64.urlsafe_b64encode(b"W" * 32).decode())
    store = WorkspaceAuthorizationStore(tmp_path / "history" / "workspace_authorization.json")
    created = store.create_workspace(issuer=ISSUER, subject="owner-sub", name="Primary")
    workspace_id = created["workspace_id"]
    owner = {"issuer": ISSUER, "subject": "owner-sub", "workspace_id": workspace_id}
    store.add_member(**owner, member_issuer=ISSUER, member_subject="view-sub", role="viewer")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="op-sub", role="operator")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="revoked-sub", role="viewer")
    store.remove_member(**owner, member_issuer=ISSUER, member_subject="revoked-sub")
    # A separate workspace the primary members do not belong to (IDOR control).
    other = store.create_workspace(issuer=ISSUER, subject="other-sub", name="Other")
    return store, workspace_id, other["workspace_id"]


def _fake_authenticate(request):
    subject = request.headers.get("x-actor-subject")
    if not subject:
        raise HTTPException(status_code=401, detail="Bearer authentication is required",
                            headers={"WWW-Authenticate": "Bearer"})
    return SimpleNamespace(issuer=ISSUER, subject=subject, email=None, display_name=None)


def _client(tmp_path, monkeypatch, store):
    monkeypatch.setattr(workspace_rbac, "authenticate_human_request", _fake_authenticate)
    monkeypatch.setattr(workspace_rbac, "_workspace_store", lambda: store)
    app = FastAPI()
    app.include_router(workspace_rbac.create_workspace_router())
    return TestClient(app, base_url="https://app.example.test")


def _as(subject):
    return {"x-actor-subject": subject}


def test_list_workspaces_returns_only_callers_active_memberships(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.get("/identity/workspaces", headers=_as("owner-sub"))
    assert response.status_code == 200
    data = response.json()
    assert data["actor"]["subject"] == "owner-sub"
    assert data["workspaces"] == [{"workspace_id": workspace_id, "name": "Primary", "role": "owner"}]
    assert response.headers["cache-control"] == "no-store, private"


def test_list_workspaces_is_empty_for_non_member(tmp_path, monkeypatch):
    store, _workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.get("/identity/workspaces", headers=_as("nobody-sub"))
    assert response.status_code == 200
    assert response.json()["workspaces"] == []


def test_list_workspaces_requires_authentication(tmp_path, monkeypatch):
    store, _workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.get("/identity/workspaces")
    assert response.status_code == 401


def test_members_route_allows_a_role_with_members_read(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.get(f"/identity/workspaces/{workspace_id}/members", headers=_as("owner-sub"))
    assert response.status_code == 200
    subjects = {m["subject"] for m in response.json()["members"]}
    assert "owner-sub" in subjects and "op-sub" in subjects


def test_members_route_allows_viewer_but_denies_operator(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    assert client.get(f"/identity/workspaces/{workspace_id}/members",
                      headers=_as("view-sub")).status_code == 200
    # operator role lacks workspace.members.read.
    assert client.get(f"/identity/workspaces/{workspace_id}/members",
                      headers=_as("op-sub")).status_code == 403


def test_members_route_denies_non_member_without_leaking_existence(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    # other-sub owns a different workspace but is not a member of this one.
    response = client.get(f"/identity/workspaces/{workspace_id}/members", headers=_as("other-sub"))
    assert response.status_code == 403
    # An unknown workspace id yields the same 403, so existence cannot be probed.
    unknown = client.get("/identity/workspaces/ffffffffffffffffffffffffffffffff/members",
                         headers=_as("owner-sub"))
    assert unknown.status_code == 403


def test_members_route_denies_revoked_member(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.get(f"/identity/workspaces/{workspace_id}/members", headers=_as("revoked-sub"))
    assert response.status_code == 403


def test_members_route_requires_authentication(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    assert client.get(f"/identity/workspaces/{workspace_id}/members").status_code == 401


def test_create_workspace_makes_caller_the_owner(tmp_path, monkeypatch):
    store, _workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    response = client.post("/identity/workspaces", headers=_as("fresh-sub"), json={"name": "New Team"})
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "New Team" and body["role"] == "owner"
    listing = client.get("/identity/workspaces", headers=_as("fresh-sub")).json()["workspaces"]
    assert any(w["workspace_id"] == body["workspace_id"] and w["role"] == "owner" for w in listing)


def test_create_workspace_requires_authentication(tmp_path, monkeypatch):
    store, _workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    assert client.post("/identity/workspaces", json={"name": "X"}).status_code == 401


def test_create_workspace_rejects_bad_name_and_extra_fields(tmp_path, monkeypatch):
    store, _workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    assert client.post("/identity/workspaces", headers=_as("fresh-sub"),
                       json={"name": "  "}).status_code == 400
    assert client.post("/identity/workspaces", headers=_as("fresh-sub"),
                       json={"name": "X", "role": "owner"}).status_code == 400


def test_add_member_requires_manage_permission(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    new_member = {"issuer": ISSUER, "subject": "added-sub", "role": "viewer"}
    # Owner has workspace.members.manage.
    added = client.post(f"/identity/workspaces/{workspace_id}/members",
                        headers=_as("owner-sub"), json=new_member)
    assert added.status_code == 201
    subjects = {m["subject"] for m in
                client.get(f"/identity/workspaces/{workspace_id}/members",
                           headers=_as("owner-sub")).json()["members"]}
    assert "added-sub" in subjects
    # Viewer cannot manage members.
    denied = client.post(f"/identity/workspaces/{workspace_id}/members",
                         headers=_as("view-sub"), json={"issuer": ISSUER, "subject": "x", "role": "viewer"})
    assert denied.status_code == 403


def test_add_member_rejects_bad_role_and_bad_identity(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    assert client.post(f"/identity/workspaces/{workspace_id}/members", headers=_as("owner-sub"),
                       json={"issuer": ISSUER, "subject": "s", "role": "owner"}).status_code == 400
    assert client.post(f"/identity/workspaces/{workspace_id}/members", headers=_as("owner-sub"),
                       json={"issuer": "http://insecure", "subject": "s", "role": "viewer"}).status_code == 400


def test_remove_member_revokes_and_protects_last_owner(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    removed = client.request("DELETE", f"/identity/workspaces/{workspace_id}/members",
                             headers=_as("owner-sub"), json={"issuer": ISSUER, "subject": "view-sub"})
    assert removed.status_code == 200
    members = {m["subject"]: m["status"] for m in
               client.get(f"/identity/workspaces/{workspace_id}/members",
                          headers=_as("owner-sub")).json()["members"]}
    assert members["view-sub"] == "revoked"
    # The sole remaining owner cannot be removed.
    last_owner = client.request("DELETE", f"/identity/workspaces/{workspace_id}/members",
                                headers=_as("owner-sub"), json={"issuer": ISSUER, "subject": "owner-sub"})
    assert last_owner.status_code == 409


def test_remove_member_requires_manage_permission(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)
    client = _client(tmp_path, monkeypatch, store)
    denied = client.request("DELETE", f"/identity/workspaces/{workspace_id}/members",
                            headers=_as("view-sub"), json={"issuer": ISSUER, "subject": "op-sub"})
    assert denied.status_code == 403


def test_dependency_fails_closed_when_store_unavailable(tmp_path, monkeypatch):
    store, workspace_id, _other = _seeded_store(tmp_path, monkeypatch)

    def _broken_store():
        raise OSError("workspace store unavailable")

    monkeypatch.setattr(workspace_rbac, "authenticate_human_request", _fake_authenticate)
    monkeypatch.setattr(workspace_rbac, "_workspace_store", _broken_store)
    app = FastAPI()
    app.include_router(workspace_rbac.create_workspace_router())
    client = TestClient(app, base_url="https://app.example.test")
    response = client.get(f"/identity/workspaces/{workspace_id}/members", headers=_as("owner-sub"))
    assert response.status_code == 503

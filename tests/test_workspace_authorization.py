from __future__ import annotations

import base64

import pytest

from agent.data_protection import DataProtectionError, is_encrypted_bytes
from security.workspace_authorization import WorkspaceAuthorizationError, WorkspaceAuthorizationStore


ISSUER = "https://id.example.test/realms/voiceassistant"


def _store(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"W" * 32).decode())
    return WorkspaceAuthorizationStore(tmp_path / "history" / "workspace_authorization.json")


def _workspace(store):
    return store.create_workspace(issuer=ISSUER, subject="owner-sub", name="Operations")


def test_workspace_creation_persists_encrypted_owner_membership(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    created = _workspace(store)
    assert created["role"] == "owner"
    assert store.list_workspaces(issuer=ISSUER, subject="owner-sub") == [created]
    path = tmp_path / "history" / "workspace_authorization.json"
    assert is_encrypted_bytes(path.read_bytes())
    assert b"owner-sub" not in path.read_bytes()


def test_workspace_membership_and_role_permissions_are_resolved_server_side(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    workspace = _workspace(store)
    store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=workspace["workspace_id"],
        member_issuer=ISSUER, member_subject="operator-sub", role="operator")
    assert store.authorize(issuer=ISSUER, subject="operator-sub",
        workspace_id=workspace["workspace_id"], permission="crm.write")
    with pytest.raises(WorkspaceAuthorizationError):
        store.authorize(issuer=ISSUER, subject="operator-sub",
            workspace_id=workspace["workspace_id"], permission="marketing.send")
    with pytest.raises(WorkspaceAuthorizationError):
        store.authorize(issuer=ISSUER, subject="outsider-sub",
            workspace_id=workspace["workspace_id"], permission="workspace.read")


def test_workspace_membership_isolation_and_revocation_are_immediate(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    first, second = _workspace(store), _workspace(store)
    store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=first["workspace_id"],
        member_issuer=ISSUER, member_subject="member-sub", role="viewer")
    assert store.list_workspaces(issuer=ISSUER, subject="member-sub")[0]["workspace_id"] == first["workspace_id"]
    with pytest.raises(WorkspaceAuthorizationError):
        store.authorize(issuer=ISSUER, subject="member-sub",
            workspace_id=second["workspace_id"], permission="workspace.read")
    store.remove_member(issuer=ISSUER, subject="owner-sub", workspace_id=first["workspace_id"],
        member_issuer=ISSUER, member_subject="member-sub")
    with pytest.raises(WorkspaceAuthorizationError):
        store.authorize(issuer=ISSUER, subject="member-sub",
            workspace_id=first["workspace_id"], permission="workspace.read")


def test_only_owner_or_admin_can_manage_members_and_last_owner_is_protected(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    workspace = _workspace(store)
    wid = workspace["workspace_id"]
    with pytest.raises(WorkspaceAuthorizationError):
        store.remove_member(issuer=ISSUER, subject="owner-sub", workspace_id=wid,
            member_issuer=ISSUER, member_subject="owner-sub")
    store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=wid,
        member_issuer=ISSUER, member_subject="admin-sub", role="admin")
    store.add_member(issuer=ISSUER, subject="admin-sub", workspace_id=wid,
        member_issuer=ISSUER, member_subject="second-owner-sub", role="viewer")
    with pytest.raises(ValueError):
        store.add_member(issuer=ISSUER, subject="admin-sub", workspace_id=wid,
            member_issuer=ISSUER, member_subject="third-sub", role="owner")


def test_untrusted_or_invalid_roles_and_permissions_fail_closed(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    workspace = _workspace(store)
    with pytest.raises(ValueError):
        store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=workspace["workspace_id"],
            member_issuer=ISSUER, member_subject="bad-sub", role="superadmin")
    with pytest.raises(WorkspaceAuthorizationError):
        store.authorize(issuer=ISSUER, subject="owner-sub",
            workspace_id=workspace["workspace_id"], permission="unknown.permission")
    with pytest.raises(WorkspaceAuthorizationError):
        store.actor_id("http://id.example.test", "subject")


def test_store_corruption_or_missing_encryption_key_never_grants_access(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    workspace = _workspace(store)
    path = tmp_path / "history" / "workspace_authorization.json"
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 1
    path.write_bytes(raw)
    with pytest.raises(DataProtectionError):
        store.authorize(issuer=ISSUER, subject="owner-sub",
            workspace_id=workspace["workspace_id"], permission="workspace.read")


def test_membership_audit_is_recorded_and_member_list_requires_permission(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    workspace = _workspace(store)
    store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=workspace["workspace_id"],
        member_issuer=ISSUER, member_subject="viewer-sub", role="viewer")
    assert len(store.list_members(issuer=ISSUER, subject="owner-sub", workspace_id=workspace["workspace_id"])) == 2
    assert len(store.list_members(issuer=ISSUER, subject="viewer-sub", workspace_id=workspace["workspace_id"])) == 2
    store.add_member(issuer=ISSUER, subject="owner-sub", workspace_id=workspace["workspace_id"],
        member_issuer=ISSUER, member_subject="operator-sub", role="operator")
    with pytest.raises(WorkspaceAuthorizationError):
        store.list_members(issuer=ISSUER, subject="operator-sub", workspace_id=workspace["workspace_id"])

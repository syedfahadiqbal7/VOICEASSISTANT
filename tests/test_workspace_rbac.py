"""Workspace RBAC dependency and /identity/workspaces route regressions."""
from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent.marketing_campaigns import MarketingCampaignStore
from agent.sales_crm import SalesCrmStore
from mobile_api import workspace_rbac
from security.approval_ledger import ApprovalLedger
from security.scanner_admission import ScannerDefinition, ScannerJobService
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


# --- Approval workflow + approval-gated scanner write ---------------------

SCAN_TARGET = "repo:payments@abc123"


class _FakeIsolatedExecutor:
    isolated = True

    def execute(self, definition, *, workspace_id, target):  # pragma: no cover - not run in route tests
        return {"findings": [], "scanner": definition.scanner_id}


def _approval_setup(tmp_path, monkeypatch, *, with_scanner=False):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"A" * 32).decode())
    store = WorkspaceAuthorizationStore(tmp_path / "history" / "workspace_authorization.json")
    wid = store.create_workspace(issuer=ISSUER, subject="owner-sub", name="AppSec")["workspace_id"]
    owner = {"issuer": ISSUER, "subject": "owner-sub", "workspace_id": wid}
    store.add_member(**owner, member_issuer=ISSUER, member_subject="sec-sub", role="security_admin")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="op-sub", role="operator")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="view-sub", role="viewer")
    ledger = ApprovalLedger(tmp_path / "history" / "approvals.json", store)
    service = None
    if with_scanner:
        source = tmp_path / "scanner_tool.py"
        source.write_text("# immutable test scanner tool\n", encoding="utf-8")
        definition = ScannerDefinition(
            scanner_id="source_scan", entry=source,
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            class_name="SourceScannerTool", tool_name="source_scan", timeout_seconds=15)
        service = ScannerJobService(tmp_path / "history" / "scanner_queue.json", store,
                                    ledger, [definition], _FakeIsolatedExecutor())
    return store, ledger, service, wid


def _approval_client(monkeypatch, store, ledger, service):
    monkeypatch.setattr(workspace_rbac, "authenticate_human_request", _fake_authenticate)
    monkeypatch.setattr(workspace_rbac, "_workspace_store", lambda: store)
    monkeypatch.setattr(workspace_rbac, "_approval_ledger", lambda: ledger)
    monkeypatch.setattr(workspace_rbac, "_scanner_service", lambda: service)
    app = FastAPI()
    app.include_router(workspace_rbac.create_workspace_router())
    return TestClient(app, base_url="https://app.example.test")


def _scan_request_body(approvals=1):
    return {"action": "scanner.scan.execute", "target": SCAN_TARGET,
            "required_permission": "scanner.jobs.submit", "required_approvals": approvals}


def test_create_approval_requires_the_actions_own_permission(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    ok = client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"),
                     json=_scan_request_body())
    assert ok.status_code == 201 and ok.json()["state"] == "pending"
    # A viewer cannot raise a request for a permission it does not hold.
    denied = client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("view-sub"),
                         json=_scan_request_body())
    assert denied.status_code == 403
    # Out-of-range approval counts are rejected.
    bad = client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"),
                      json=_scan_request_body(approvals=9))
    assert bad.status_code == 400


def test_list_approvals_requires_read_permission(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"), json=_scan_request_body())
    listed = client.get(f"/identity/workspaces/{wid}/approvals", headers=_as("sec-sub"))
    assert listed.status_code == 200 and len(listed.json()["approvals"]) == 1
    # operator lacks security.approvals.read.
    assert client.get(f"/identity/workspaces/{wid}/approvals", headers=_as("op-sub")).status_code == 403
    # An unknown state filter is a 400.
    assert client.get(f"/identity/workspaces/{wid}/approvals?state=bogus",
                      headers=_as("sec-sub")).status_code == 400


def test_get_approval_unknown_is_not_found(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    assert client.get(f"/identity/workspaces/{wid}/approvals/deadbeef",
                      headers=_as("sec-sub")).status_code == 404


def test_decide_enforces_permission_and_forbids_self_approval(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    request_id = client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"),
                             json=_scan_request_body()).json()["id"]
    # operator cannot decide (no security.approvals.decide).
    assert client.post(f"/identity/workspaces/{wid}/approvals/{request_id}/decision",
                       headers=_as("op-sub"), json={"decision": "approve"}).status_code == 403
    # requester cannot approve their own request.
    assert client.post(f"/identity/workspaces/{wid}/approvals/{request_id}/decision",
                       headers=_as("owner-sub"), json={"decision": "approve"}).status_code == 409
    # a bad decision value is a 400.
    assert client.post(f"/identity/workspaces/{wid}/approvals/{request_id}/decision",
                       headers=_as("sec-sub"), json={"decision": "maybe"}).status_code == 400
    # a different approver approves it (required_approvals=1).
    decided = client.post(f"/identity/workspaces/{wid}/approvals/{request_id}/decision",
                          headers=_as("sec-sub"), json={"decision": "approve"})
    assert decided.status_code == 200 and decided.json()["state"] == "approved"


def test_scanner_submit_requires_approval_and_consumes_it_once(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch, with_scanner=True)
    client = _approval_client(monkeypatch, store, ledger, service)
    request_id = client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"),
                             json=_scan_request_body()).json()["id"]
    client.post(f"/identity/workspaces/{wid}/approvals/{request_id}/decision",
                headers=_as("sec-sub"), json={"decision": "approve"})
    body = {"scanner_id": "source_scan", "target": SCAN_TARGET, "approval_id": request_id}
    job = client.post(f"/identity/workspaces/{wid}/scanner/jobs", headers=_as("owner-sub"), json=body)
    assert job.status_code == 201 and job.json()["status"] == "queued"
    assert "target" not in job.json()
    # The approval is one-time; a replay is refused.
    assert client.post(f"/identity/workspaces/{wid}/scanner/jobs",
                       headers=_as("owner-sub"), json=body).status_code == 409
    got = client.get(f"/identity/workspaces/{wid}/scanner/jobs/{job.json()['job_id']}",
                     headers=_as("owner-sub"))
    assert got.status_code == 200 and got.json()["status"] == "queued"


def test_scanner_submit_without_approval_is_refused(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch, with_scanner=True)
    client = _approval_client(monkeypatch, store, ledger, service)
    body = {"scanner_id": "source_scan", "target": SCAN_TARGET, "approval_id": "neverapproved"}
    assert client.post(f"/identity/workspaces/{wid}/scanner/jobs",
                       headers=_as("owner-sub"), json=body).status_code == 409


def test_scanner_submit_requires_submit_permission(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch, with_scanner=True)
    client = _approval_client(monkeypatch, store, ledger, service)
    body = {"scanner_id": "source_scan", "target": SCAN_TARGET, "approval_id": "x"}
    # viewer lacks scanner.jobs.submit; denied at the seam before any approval work.
    assert client.post(f"/identity/workspaces/{wid}/scanner/jobs",
                       headers=_as("view-sub"), json=body).status_code == 403


def test_scanner_submit_unconfigured_fails_closed(tmp_path, monkeypatch):
    store, ledger, _service, wid = _approval_setup(tmp_path, monkeypatch, with_scanner=False)
    client = _approval_client(monkeypatch, store, ledger, None)
    body = {"scanner_id": "source_scan", "target": SCAN_TARGET, "approval_id": "x"}
    assert client.post(f"/identity/workspaces/{wid}/scanner/jobs",
                       headers=_as("owner-sub"), json=body).status_code == 503


# --- CRM routes (crm.read / crm.write) on the seam ------------------------

def _crm_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"C" * 32).decode())
    store = WorkspaceAuthorizationStore(tmp_path / "history" / "workspace_authorization.json")
    wid = store.create_workspace(issuer=ISSUER, subject="owner-sub", name="Sales")["workspace_id"]
    owner = {"issuer": ISSUER, "subject": "owner-sub", "workspace_id": wid}
    store.add_member(**owner, member_issuer=ISSUER, member_subject="op-sub", role="operator")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="view-sub", role="viewer")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="sec-sub", role="security_admin")

    def _authorize(workspace_id, actor_id, action):
        permission = workspace_rbac._crm_permission_for(action)
        if permission is None:
            return False
        try:
            store.authorize_actor(actor_id=actor_id, workspace_id=workspace_id, permission=permission)
            return True
        except Exception:
            return False

    crm = SalesCrmStore(tmp_path / "history" / "sales_crm.json", authorize_workspace=_authorize)
    return store, crm, wid


def _crm_client(monkeypatch, store, crm):
    monkeypatch.setattr(workspace_rbac, "authenticate_human_request", _fake_authenticate)
    monkeypatch.setattr(workspace_rbac, "_workspace_store", lambda: store)
    monkeypatch.setattr(workspace_rbac, "_crm_store", lambda: crm)
    app = FastAPI()
    app.include_router(workspace_rbac.create_workspace_router())
    return TestClient(app, base_url="https://app.example.test")


def test_crm_create_and_list_enforce_read_and_write(tmp_path, monkeypatch):
    store, crm, wid = _crm_setup(tmp_path, monkeypatch)
    client = _crm_client(monkeypatch, store, crm)
    created = client.post(f"/identity/workspaces/{wid}/crm/companies", headers=_as("owner-sub"),
                          json={"name": "Acme", "domain": "acme.test"})
    assert created.status_code == 201 and created.json()["normalized_domain"] == "acme.test"
    listed = client.get(f"/identity/workspaces/{wid}/crm/companies", headers=_as("view-sub"))
    assert listed.status_code == 200 and len(listed.json()["records"]) == 1
    assert listed.headers["cache-control"] == "no-store, private"


def test_crm_write_denied_for_read_only_and_non_crm_roles(tmp_path, monkeypatch):
    store, crm, wid = _crm_setup(tmp_path, monkeypatch)
    client = _crm_client(monkeypatch, store, crm)
    # viewer has crm.read but not crm.write.
    assert client.post(f"/identity/workspaces/{wid}/crm/companies", headers=_as("view-sub"),
                       json={"name": "Nope"}).status_code == 403
    # security_admin has neither crm.read nor crm.write.
    assert client.post(f"/identity/workspaces/{wid}/crm/companies", headers=_as("sec-sub"),
                       json={"name": "Nope"}).status_code == 403
    assert client.get(f"/identity/workspaces/{wid}/crm/companies",
                      headers=_as("sec-sub")).status_code == 403


def test_crm_contact_lead_lifecycle_and_scoring(tmp_path, monkeypatch):
    store, crm, wid = _crm_setup(tmp_path, monkeypatch)
    client = _crm_client(monkeypatch, store, crm)
    contact = client.post(f"/identity/workspaces/{wid}/crm/contacts", headers=_as("op-sub"),
                          json={"email": "jane@acme.test", "first_name": "Jane"})
    assert contact.status_code == 201
    lead = client.post(f"/identity/workspaces/{wid}/crm/leads", headers=_as("op-sub"),
                       json={"contact_id": contact.json()["id"]})
    assert lead.status_code == 201 and lead.json()["score"] == 0
    updated = client.post(
        f"/identity/workspaces/{wid}/crm/leads/{lead.json()['id']}/qualification",
        headers=_as("op-sub"),
        json={"qualification": {"budget_confirmed": True, "authority_confirmed": True}})
    assert updated.status_code == 200 and updated.json()["score"] == 45
    leads = client.get(f"/identity/workspaces/{wid}/crm/leads", headers=_as("op-sub"))
    assert leads.status_code == 200 and len(leads.json()["records"]) == 1


def test_crm_validation_duplicate_and_not_found_mapping(tmp_path, monkeypatch):
    store, crm, wid = _crm_setup(tmp_path, monkeypatch)
    client = _crm_client(monkeypatch, store, crm)
    # invalid email -> 400
    assert client.post(f"/identity/workspaces/{wid}/crm/contacts", headers=_as("owner-sub"),
                       json={"email": "not-an-email"}).status_code == 400
    # lead referencing an unknown contact -> 400
    assert client.post(f"/identity/workspaces/{wid}/crm/leads", headers=_as("owner-sub"),
                       json={"contact_id": "missing"}).status_code == 400
    # duplicate company domain -> 409
    client.post(f"/identity/workspaces/{wid}/crm/companies", headers=_as("owner-sub"),
                json={"name": "Acme", "domain": "acme.test"})
    assert client.post(f"/identity/workspaces/{wid}/crm/companies", headers=_as("owner-sub"),
                       json={"name": "Acme Two", "domain": "acme.test"}).status_code == 409
    # qualification update on an unknown lead -> 404
    assert client.post(f"/identity/workspaces/{wid}/crm/leads/missing/qualification",
                       headers=_as("owner-sub"),
                       json={"qualification": {"budget_confirmed": True}}).status_code == 404
    # unknown entity -> 400
    assert client.get(f"/identity/workspaces/{wid}/crm/widgets",
                      headers=_as("owner-sub")).status_code == 400


# --- Security audit feed (security.approvals.read) ------------------------

def test_audit_returns_member_and_approval_events_for_admins(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    client.post(f"/identity/workspaces/{wid}/approvals", headers=_as("owner-sub"),
                json=_scan_request_body())
    audit = client.get(f"/identity/workspaces/{wid}/audit", headers=_as("sec-sub"))
    assert audit.status_code == 200
    body = audit.json()
    actions = {entry["action"] for entry in body["membership_events"]}
    assert "workspace.created" in actions and "workspace.member.added" in actions
    assert len(body["approval_requests"]) == 1
    assert audit.headers["cache-control"] == "no-store, private"


def test_audit_denied_without_approvals_read(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    # operator and viewer lack security.approvals.read.
    assert client.get(f"/identity/workspaces/{wid}/audit", headers=_as("op-sub")).status_code == 403
    assert client.get(f"/identity/workspaces/{wid}/audit", headers=_as("view-sub")).status_code == 403


def test_audit_rejects_bad_limit(tmp_path, monkeypatch):
    store, ledger, service, wid = _approval_setup(tmp_path, monkeypatch)
    client = _approval_client(monkeypatch, store, ledger, service)
    assert client.get(f"/identity/workspaces/{wid}/audit?limit=abc",
                      headers=_as("owner-sub")).status_code == 400
    assert client.get(f"/identity/workspaces/{wid}/audit?limit=0",
                      headers=_as("owner-sub")).status_code == 400


# --- Marketing campaign routes (marketing.read / write / send) ------------

def _marketing_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"M" * 32).decode())
    store = WorkspaceAuthorizationStore(tmp_path / "history" / "workspace_authorization.json")
    wid = store.create_workspace(issuer=ISSUER, subject="owner-sub", name="Growth")["workspace_id"]
    owner = {"issuer": ISSUER, "subject": "owner-sub", "workspace_id": wid}
    store.add_member(**owner, member_issuer=ISSUER, member_subject="op-sub", role="operator")
    store.add_member(**owner, member_issuer=ISSUER, member_subject="view-sub", role="viewer")

    def _authorize(workspace_id, actor_id, action):
        permission = workspace_rbac._marketing_permission_for(action)
        if permission is None:
            return False
        try:
            store.authorize_actor(actor_id=actor_id, workspace_id=workspace_id, permission=permission)
            return True
        except Exception:
            return False

    mkt = MarketingCampaignStore(tmp_path / "history" / "marketing.json", authorize_workspace=_authorize)
    return store, mkt, wid


def _marketing_client(monkeypatch, store, mkt):
    monkeypatch.setattr(workspace_rbac, "authenticate_human_request", _fake_authenticate)
    monkeypatch.setattr(workspace_rbac, "_workspace_store", lambda: store)
    monkeypatch.setattr(workspace_rbac, "_marketing_store", lambda: mkt)
    app = FastAPI()
    app.include_router(workspace_rbac.create_workspace_router())
    return TestClient(app, base_url="https://app.example.test")


def test_marketing_create_and_list_enforce_read_and_write(tmp_path, monkeypatch):
    store, mkt, wid = _marketing_setup(tmp_path, monkeypatch)
    client = _marketing_client(monkeypatch, store, mkt)
    created = client.post(f"/identity/workspaces/{wid}/marketing/campaigns", headers=_as("op-sub"),
                          json={"name": "Spring", "subject": "Hi", "body": "Hello"})
    assert created.status_code == 201 and created.json()["status"] == "draft"
    assert client.get(f"/identity/workspaces/{wid}/marketing/campaigns",
                      headers=_as("view-sub")).status_code == 200
    # viewer has marketing.read but not marketing.write.
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns", headers=_as("view-sub"),
                       json={"name": "No"}).status_code == 403


def test_marketing_send_requires_send_permission(tmp_path, monkeypatch):
    store, mkt, wid = _marketing_setup(tmp_path, monkeypatch)
    client = _marketing_client(monkeypatch, store, mkt)
    campaign_id = client.post(f"/identity/workspaces/{wid}/marketing/campaigns", headers=_as("owner-sub"),
                              json={"name": "Spring", "subject": "Hi", "body": "Hello"}).json()["id"]
    # operator has marketing.write but NOT marketing.send.
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/send",
                       headers=_as("op-sub")).status_code == 403
    sent = client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/send",
                       headers=_as("owner-sub"))
    assert sent.status_code == 200 and sent.json()["status"] == "sent"


def test_marketing_update_send_state_and_validation_mapping(tmp_path, monkeypatch):
    store, mkt, wid = _marketing_setup(tmp_path, monkeypatch)
    client = _marketing_client(monkeypatch, store, mkt)
    campaign_id = client.post(f"/identity/workspaces/{wid}/marketing/campaigns",
                              headers=_as("op-sub"), json={"name": "Spring"}).json()["id"]
    # a draft with no subject/body cannot be sent -> 409
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/send",
                       headers=_as("owner-sub")).status_code == 409
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/content",
                       headers=_as("op-sub"), json={"subject": "S", "body": "B"}).status_code == 200
    client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/send", headers=_as("owner-sub"))
    # a sent campaign can no longer be edited -> 409
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns/{campaign_id}/content",
                       headers=_as("op-sub"), json={"subject": "X"}).status_code == 409
    # unknown campaign -> 404, unsupported channel -> 400
    assert client.get(f"/identity/workspaces/{wid}/marketing/campaigns/missing",
                      headers=_as("owner-sub")).status_code == 404
    assert client.post(f"/identity/workspaces/{wid}/marketing/campaigns", headers=_as("op-sub"),
                       json={"name": "X", "channel": "sms"}).status_code == 400

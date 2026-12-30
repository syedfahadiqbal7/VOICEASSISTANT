from __future__ import annotations

import base64

import pytest

from agent.data_protection import is_encrypted_bytes
from security.approval_ledger import ApprovalError, ApprovalLedger
from security.workspace_authorization import WorkspaceAuthorizationStore

ISSUER = "https://id.example.test/realms/voiceassistant"


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"A" * 32).decode())
    workspaces = WorkspaceAuthorizationStore(tmp_path / "workspace.json")
    workspace = workspaces.create_workspace(issuer=ISSUER, subject="requester", name="Security")
    wid = workspace["workspace_id"]
    for subject in ("approver-one", "approver-two"):
        workspaces.add_member(issuer=ISSUER, subject="requester", workspace_id=wid,
            member_issuer=ISSUER, member_subject=subject, role="security_admin")
    ledger = ApprovalLedger(tmp_path / "approvals.json", workspaces)
    return workspaces, ledger, wid


def _request(ledger, wid):
    return ledger.create_request(issuer=ISSUER, subject="requester", workspace_id=wid,
        action="scanner.scan.execute", target="repository:payments@abc123",
        required_permission="scanner.jobs.submit", required_approvals=2)


def test_two_distinct_security_approvers_required_and_one_time_consumption(tmp_path, monkeypatch):
    workspaces, ledger, wid = _setup(tmp_path, monkeypatch)
    request = _request(ledger, wid)
    rid = request["id"]
    with pytest.raises(ApprovalError, match="Requester cannot"):
        ledger.decide(issuer=ISSUER, subject="requester", request_id=rid, decision="approve")
    first = ledger.decide(issuer=ISSUER, subject="approver-one", request_id=rid, decision="approve")
    assert first["state"] == "pending"
    approved = ledger.decide(issuer=ISSUER, subject="approver-two", request_id=rid, decision="approve")
    assert approved["state"] == "approved"
    consumed = ledger.consume(issuer=ISSUER, subject="requester", request_id=rid,
        workspace_id=wid, action="scanner.scan.execute", target="repository:payments@abc123")
    assert consumed["state"] == "consumed"
    with pytest.raises(ApprovalError, match="unused"):
        ledger.consume(issuer=ISSUER, subject="requester", request_id=rid,
            workspace_id=wid, action="scanner.scan.execute", target="repository:payments@abc123")


def test_approval_is_bound_to_workspace_action_and_exact_target(tmp_path, monkeypatch):
    workspaces, ledger, wid = _setup(tmp_path, monkeypatch)
    request = _request(ledger, wid)
    rid = request["id"]
    ledger.decide(issuer=ISSUER, subject="approver-one", request_id=rid, decision="approve")
    ledger.decide(issuer=ISSUER, subject="approver-two", request_id=rid, decision="approve")
    with pytest.raises(ApprovalError, match="scope"):
        ledger.consume(issuer=ISSUER, subject="requester", request_id=rid,
            workspace_id="different-workspace", action="scanner.scan.execute", target="repository:payments@abc123")
    with pytest.raises(ApprovalError, match="scope"):
        ledger.consume(issuer=ISSUER, subject="requester", request_id=rid,
            workspace_id=wid, action="scanner.scan.delete", target="repository:payments@abc123")
    with pytest.raises(ApprovalError, match="target"):
        ledger.consume(issuer=ISSUER, subject="requester", request_id=rid,
            workspace_id=wid, action="scanner.scan.execute", target="repository:other@abc123")
    assert ledger.get_request(issuer=ISSUER, subject="requester", request_id=rid)["state"] == "approved"


def test_rejection_is_terminal_and_decider_must_have_current_rbac(tmp_path, monkeypatch):
    workspaces, ledger, wid = _setup(tmp_path, monkeypatch)
    request = _request(ledger, wid)
    rid = request["id"]
    ledger.decide(issuer=ISSUER, subject="approver-one", request_id=rid, decision="reject", comment="Risk")
    with pytest.raises(ApprovalError, match="no longer pending"):
        ledger.decide(issuer=ISSUER, subject="approver-two", request_id=rid, decision="approve")
    workspaces.remove_member(issuer=ISSUER, subject="requester", workspace_id=wid,
        member_issuer=ISSUER, member_subject="approver-two")
    request2 = _request(ledger, wid)
    with pytest.raises(ApprovalError, match="authorization"):
        ledger.decide(issuer=ISSUER, subject="approver-two", request_id=request2["id"], decision="approve")


def test_approval_ledger_is_encrypted_and_corruption_fails_closed(tmp_path, monkeypatch):
    workspaces, ledger, wid = _setup(tmp_path, monkeypatch)
    request = _request(ledger, wid)
    path = tmp_path / "approvals.json"
    assert is_encrypted_bytes(path.read_bytes())
    assert b"repository:payments" not in path.read_bytes()
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 1
    path.write_bytes(raw)
    with pytest.raises(Exception):
        ledger.get_request(issuer=ISSUER, subject="requester", request_id=request["id"])


@pytest.mark.parametrize("kwargs", [
    {"required_approvals": 0}, {"required_approvals": 4},
    {"ttl_seconds": 59}, {"ttl_seconds": 3601},
])
def test_approval_request_bounds_are_enforced(tmp_path, monkeypatch, kwargs):
    workspaces, ledger, wid = _setup(tmp_path, monkeypatch)
    options = {"required_approvals": 2, "ttl_seconds": 900}
    options.update(kwargs)
    with pytest.raises(ValueError):
        ledger.create_request(issuer=ISSUER, subject="requester", workspace_id=wid,
            action="scanner.scan.execute", target="repository:payments@abc123",
            required_permission="scanner.jobs.submit", **options)

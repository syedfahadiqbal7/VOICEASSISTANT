from __future__ import annotations

import base64
import hashlib

import pytest

from agent.data_protection import is_encrypted_bytes
from security.approval_ledger import ApprovalLedger
from security.scanner_admission import (
    ScannerAdmissionError, ScannerDefinition, ScannerJobService,
)
from security.workspace_authorization import WorkspaceAuthorizationStore

ISSUER = "https://id.example.test/realms/voiceassistant"
TARGET = "repo:payments@abc123"


class FakeIsolatedExecutor:
    isolated = True

    def __init__(self):
        self.calls = []

    def execute(self, definition, *, workspace_id, target):
        self.calls.append((definition.scanner_id, workspace_id, target))
        return {"findings": [], "summary": "No configured test findings", "scanner": definition.scanner_id}


class UnsafeExecutor:
    isolated = False


def _setup(tmp_path, monkeypatch, executor=None):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"S" * 32).decode())
    workspaces = WorkspaceAuthorizationStore(tmp_path / "workspace.json")
    workspace = workspaces.create_workspace(issuer=ISSUER, subject="requester", name="AppSec")
    wid = workspace["workspace_id"]
    for subject in ("approver-one", "approver-two"):
        workspaces.add_member(issuer=ISSUER, subject="requester", workspace_id=wid,
            member_issuer=ISSUER, member_subject=subject, role="security_admin")
    approvals = ApprovalLedger(tmp_path / "approvals.json", workspaces)
    source = tmp_path / "scanner_tool.py"
    source.write_text("# immutable test scanner tool\n", encoding="utf-8")
    definition = ScannerDefinition(
        scanner_id="source_scan", entry=source,
        sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        class_name="SourceScannerTool", tool_name="source_scan", timeout_seconds=15,
    )
    if executor is None:
        executor = FakeIsolatedExecutor()
    service = ScannerJobService(tmp_path / "scanner_queue.json", workspaces,
        approvals, [definition], executor)
    return workspaces, approvals, service, executor, wid


def _approved_request(approvals, wid):
    request = approvals.create_request(issuer=ISSUER, subject="requester",
        workspace_id=wid, action="scanner.scan.execute", target=TARGET,
        required_permission="scanner.jobs.submit", required_approvals=2)
    approvals.decide(issuer=ISSUER, subject="approver-one",
        request_id=request["id"], decision="approve")
    approvals.decide(issuer=ISSUER, subject="approver-two",
        request_id=request["id"], decision="approve")
    return request["id"]


def test_scanner_job_requires_two_person_approval_and_consumes_it_once(tmp_path, monkeypatch):
    workspaces, approvals, service, executor, wid = _setup(tmp_path, monkeypatch)
    approval_id = _approved_request(approvals, wid)
    job = service.submit(issuer=ISSUER, subject="requester", workspace_id=wid,
        scanner_id="source_scan", target=TARGET, approval_id=approval_id)
    assert job["status"] == "queued"
    assert "target" not in job
    assert service.get_job(issuer=ISSUER, subject="requester", job_id=job["job_id"])["status"] == "queued"
    with pytest.raises(Exception, match="unused"):
        service.submit(issuer=ISSUER, subject="requester", workspace_id=wid,
            scanner_id="source_scan", target=TARGET, approval_id=approval_id)
    result = service.run_next()
    assert result["status"] == "completed"
    assert result["result"]["findings"] == []
    assert executor.calls == [("source_scan", wid, TARGET)]
    assert is_encrypted_bytes((tmp_path / "scanner_queue.json").read_bytes())
    assert TARGET.encode() not in (tmp_path / "scanner_queue.json").read_bytes()


def test_scanner_admission_fails_closed_without_isolated_executor(tmp_path, monkeypatch):
    workspaces, approvals, service, _, wid = _setup(tmp_path, monkeypatch, executor=None)
    service.executor = None
    approval_id = _approved_request(approvals, wid)
    with pytest.raises(ScannerAdmissionError, match="isolated"):
        service.submit(issuer=ISSUER, subject="requester", workspace_id=wid,
            scanner_id="source_scan", target=TARGET, approval_id=approval_id)


def test_same_user_process_executor_is_rejected(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="OS isolation"):
        _setup(tmp_path, monkeypatch, executor=UnsafeExecutor())


def test_unknown_scanner_and_modified_scanner_source_are_rejected(tmp_path, monkeypatch):
    workspaces, approvals, service, executor, wid = _setup(tmp_path, monkeypatch)
    approval_id = _approved_request(approvals, wid)
    with pytest.raises(ScannerAdmissionError, match="not registered"):
        service.submit(issuer=ISSUER, subject="requester", workspace_id=wid,
            scanner_id="unregistered", target=TARGET, approval_id=approval_id)
    definition = service.definitions["source_scan"]
    definition.entry.write_text("# modified after registration\n", encoding="utf-8")
    with pytest.raises(ValueError, match="digest"):
        service.submit(issuer=ISSUER, subject="requester", workspace_id=wid,
            scanner_id="source_scan", target=TARGET, approval_id=approval_id)


def test_revoked_submitter_is_cancelled_before_worker_execution(tmp_path, monkeypatch):
    workspaces, approvals, service, executor, wid = _setup(tmp_path, monkeypatch)
    workspaces.add_member(issuer=ISSUER, subject="requester", workspace_id=wid,
        member_issuer=ISSUER, member_subject="operator-sub", role="operator")
    request = approvals.create_request(issuer=ISSUER, subject="operator-sub",
        workspace_id=wid, action="scanner.scan.execute", target=TARGET,
        required_permission="scanner.jobs.submit", required_approvals=2)
    approvals.decide(issuer=ISSUER, subject="approver-one",
        request_id=request["id"], decision="approve")
    approvals.decide(issuer=ISSUER, subject="approver-two",
        request_id=request["id"], decision="approve")
    job = service.submit(issuer=ISSUER, subject="operator-sub", workspace_id=wid,
        scanner_id="source_scan", target=TARGET, approval_id=request["id"])
    workspaces.remove_member(issuer=ISSUER, subject="requester", workspace_id=wid,
        member_issuer=ISSUER, member_subject="operator-sub")
    cancelled = service.run_next()
    assert cancelled["job_id"] == job["job_id"]
    assert cancelled["status"] == "cancelled"
    assert cancelled["error_code"] == "submitter_authorization_revoked"
    assert executor.calls == []

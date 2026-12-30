from __future__ import annotations

import json
import io
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent.data_protection import is_encrypted_bytes
from security.control_plane import (
    AdmissionDenied, AuthorizationDenied, SecurityControlPlane,
)
from security.engagement_store import SecurityEngagementStore
from security.oidc_identity import HumanPrincipal, WorkerPrincipal, IdentityError, KeycloakOIDCVerifier, OIDCSettings
from security.scan_scope import AuthorizedScanScope
from security.scanner_worker import DockerScannerWorker, ScannerExecutionError, ScannerResult, normalize_findings
from security.evidence_store import EvidenceStore
from security.api import create_security_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from security.worker_daemon import KeycloakWorkerTokenProvider


NOW = datetime.now(timezone.utc)


def principal(subject, roles=(), email=None):
    return HumanPrincipal(subject, "https://id.example.test/realms/voice", email or f"{subject}@example.test",
                          subject, frozenset(roles), {})


def make_scope(root, **overrides):
    values = {
        "workspace_id": "workspace-a", "engagement_id": "eng-001",
        "authorized_by": "operator-1", "authorization_reference": "CHANGE-1001",
        "starts_at": NOW - timedelta(minutes=2), "expires_at": NOW + timedelta(hours=2),
        "allowed_scan_types": ("static_code", "secret_scan", "dependency_scan"),
        "repository_roots": (str(root),), "allow_production": False,
    }
    values.update(overrides)
    return AuthorizedScanScope(**values)


def setup_plane(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "ab" * 32)
    repo = tmp_path / "repo"
    repo.mkdir()
    store = SecurityEngagementStore(tmp_path / "engagements.json")
    plane = SecurityControlPlane(tmp_path / "control.json", store)
    admin = principal("owner-1", {"platform_admin"})
    operator = principal("operator-1")
    approver = principal("approver-1")
    plane.create_workspace(admin, "workspace-a", "Security workspace")
    plane.add_member(admin, "workspace-a", operator, "security_operator")
    plane.add_member(admin, "workspace-a", approver, "security_approver")
    return plane, store, admin, operator, approver, repo


def approve_scope(plane, operator, approver, scope):
    approval = plane.request_approval(operator, scope, "Approved internal repository assessment")
    with pytest.raises(AuthorizationDenied):
        plane.approve(operator, approval, "I approve my own request")
    plane.approve(approver, approval, "Reviewed the signed change request")
    return approval


def test_workspace_rbac_and_two_person_approval_bind_exact_scope(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    record_id = plane.create_engagement(operator, scope, approval)
    assert len(record_id) == 32
    assert store.get("eng-001") == scope
    assert is_encrypted_bytes((tmp_path / "control.json").read_bytes())


def test_approval_cannot_be_reused_or_applied_to_modified_scope(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    changed = make_scope(repo, allowed_scan_types=("static_code",))
    with pytest.raises(AdmissionDenied, match="exact authorization scope"):
        plane.create_engagement(operator, changed, approval)
    plane.create_engagement(operator, scope, approval)
    with pytest.raises(AdmissionDenied, match="unused"):
        plane.create_engagement(operator, scope, approval)


def test_job_admission_claim_and_completion_are_bound_to_approval(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    plane.create_engagement(operator, scope, approval)
    job_id = plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                               approval_id=approval, scan_type="static_code",
                               scanner="semgrep", target=str(repo))
    worker = WorkerPrincipal("worker-1", "https://id.example.test/realms/voice", "voiceassistant-scanner-worker", frozenset({"scanner_worker"}))
    job = plane.claim_job(worker, job_id)
    assert job["status"] == "running"
    plane.complete_job(worker, job_id, succeeded=True, evidence_digest="a" * 64)


def test_revocation_blocks_queued_scan_before_worker_claim(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    plane.create_engagement(operator, scope, approval)
    job_id = plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                               approval_id=approval, scan_type="static_code",
                               scanner="semgrep", target=str(repo))
    assert plane.revoke_engagement(approver, "workspace-a", "eng-001", "Change window closed")
    with pytest.raises(AdmissionDenied, match="not queued"):
        plane.claim_job(WorkerPrincipal("worker-1", "https://id.example.test/realms/voice", "voiceassistant-scanner-worker", frozenset({"scanner_worker"})), job_id)


def test_revocation_cancels_running_worker_and_invalidates_heartbeat(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    plane.create_engagement(operator, scope, approval)
    job_id = plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                               approval_id=approval, scan_type="static_code",
                               scanner="semgrep", target=str(repo))
    worker = WorkerPrincipal("worker-1", "https://id.example.test/realms/voice",
                             "voiceassistant-scanner-worker", frozenset({"scanner_worker"}))
    plane.claim_job(worker, job_id)
    assert plane.job_still_authorized(worker, job_id) is True
    assert plane.revoke_engagement(approver, "workspace-a", "eng-001", "Emergency stop requested")
    assert plane.job_still_authorized(worker, job_id) is False
    plane.complete_job(worker, job_id, succeeded=False)


def test_evidence_is_encrypted_and_workspace_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "cd" * 32)
    store = EvidenceStore(tmp_path / "evidence")
    result = ScannerResult("gitleaks", 1, "b" * 64,
                           ({"scanner": "gitleaks", "rule_id": "generic", "severity": "HIGH",
                             "file": "config.env", "line": 4, "title": "Potential secret"},))
    digest = store.save("workspace-a", "job-001", result)
    path = tmp_path / "evidence" / "workspace-a" / "job-001.json"
    assert digest == "b" * 64 and is_encrypted_bytes(path.read_bytes())
    assert store.read("workspace-a", "job-001")["findings"][0]["title"] == "Potential secret"
    with pytest.raises(ValueError, match="unavailable|invalid"):
        store.read("workspace-b", "job-001")


def test_workspace_viewer_can_read_job_and_evidence_only_inside_own_workspace(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    viewer = principal("viewer-1")
    plane.add_member(admin, "workspace-a", viewer, "security_viewer")
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    plane.create_engagement(operator, scope, approval)
    job_id = plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                               approval_id=approval, scan_type="static_code",
                               scanner="semgrep", target=str(repo))
    assert plane.get_job(viewer, "workspace-a", job_id)["status"] == "queued"
    assert plane.list_jobs(viewer, "workspace-a")[0]["job_id"] == job_id
    with pytest.raises(AuthorizationDenied):
        plane.get_job(principal("outsider"), "workspace-a", job_id)

    evidence = EvidenceStore(tmp_path / "evidence")
    evidence.save("workspace-a", job_id, ScannerResult(
        "semgrep", 0, "d" * 64,
        ({"scanner": "semgrep", "rule_id": "test.rule", "severity": "HIGH",
          "file": "src/app.py", "line": 8, "title": "Test finding"},),
    ))
    class FakeVerifier:
        def verify(self, token):
            if token != "viewer-token":
                raise IdentityError("invalid token")
            return viewer
        def verify_worker(self, token, client_id):
            raise IdentityError("not a worker")
    app = FastAPI()
    app.include_router(create_security_router(
        verifier=FakeVerifier(), control_plane=plane, worker_client_id="worker-client",
        evidence_store=evidence,
    ))
    client = TestClient(app, base_url="https://testserver")
    response = client.get(
        f"/security/workspaces/workspace-a/scans/{job_id}/evidence",
        headers={"Authorization": "Bearer viewer-token"},
    )
    assert response.status_code == 200
    assert response.json()["findings"][0]["rule_id"] == "test.rule"


def test_unauthorized_scanner_and_wrong_scan_type_are_rejected(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    scope = make_scope(repo)
    approval = approve_scope(plane, operator, approver, scope)
    plane.create_engagement(operator, scope, approval)
    with pytest.raises(AdmissionDenied, match="not registered"):
        plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                          approval_id=approval, scan_type="static_code",
                          scanner="unknown", target=str(repo))
    with pytest.raises(AdmissionDenied, match="not registered"):
        plane.submit_scan(operator, workspace_id="workspace-a", engagement_id="eng-001",
                          approval_id=approval, scan_type="secret_scan",
                          scanner="semgrep", target=str(repo))


def test_operator_cannot_grant_approver_role_or_admin_role(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="membership"):
        plane.add_member(admin, "workspace-a", principal("intruder"), "platform_admin")
    with pytest.raises(AuthorizationDenied):
        plane.add_member(operator, "workspace-a", principal("intruder"), "security_operator")
    with pytest.raises(ValueError, match="owner role"):
        plane.add_member(admin, "workspace-a", admin, "security_viewer")


class _Response:
    def __init__(self, payload):
        self.payload = payload
    def raise_for_status(self):
        return None
    def json(self):
        return self.payload


class _Http:
    def __init__(self, payload):
        self.payload = payload
    def get(self, url, timeout):
        return _Response(self.payload)


def test_oidc_requires_tls_discovery_verified_email_and_known_roles(monkeypatch):
    issuer = "https://id.example.test/realms/voice"
    metadata = {"issuer": issuer, "jwks_uri": "https://id.example.test/realms/voice/protocol/openid-connect/certs"}
    class Key:
        key = object()
    class Jwks:
        def __init__(self, *args, **kwargs):
            pass
        def get_signing_key_from_jwt(self, token):
            return Key()
    monkeypatch.setattr("security.oidc_identity.jwt.PyJWKClient", Jwks)
    claims = {
        "iss": issuer, "sub": "human-1", "aud": "voice-api", "iat": 100, "exp": 9999999999,
        "email": "person@example.test", "email_verified": True, "preferred_username": "person", "azp": "voiceassistant-mobile",
        "realm_access": {"roles": ["security_operator", "made_up_role"]},
    }
    monkeypatch.setattr("security.oidc_identity.jwt.decode", lambda *a, **k: claims)
    verifier = KeycloakOIDCVerifier(OIDCSettings(issuer, "voice-api", "voice-mobile"), http=_Http(metadata))
    identity = verifier.verify("signed.jwt")
    assert identity.subject == "human-1"
    assert identity.roles == frozenset({"security_operator"})
    claims["email_verified"] = False
    with pytest.raises(IdentityError, match="verified human"):
        verifier.verify("signed.jwt")
    claims["email_verified"] = True
    claims["azp"] = "untrusted-client"
    with pytest.raises(IdentityError, match="authorized party"):
        verifier.verify("signed.jwt")


def test_security_http_api_requires_tls_and_verified_bearer_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "ef" * 32)
    admin = principal("api-admin", {"platform_admin"})
    class FakeVerifier:
        def verify(self, token):
            if token != "test-human-token":
                raise IdentityError("bad token")
            return admin
        def verify_worker(self, token, client_id):
            raise IdentityError("not a worker")
    control = SecurityControlPlane(tmp_path / "api-control.json",
                                   SecurityEngagementStore(tmp_path / "api-engagements.json"))
    app = FastAPI()
    app.include_router(create_security_router(
        verifier=FakeVerifier(), control_plane=control, worker_client_id="worker-client"
    ))
    secure = TestClient(app, base_url="https://testserver")
    response = secure.post("/security/workspaces",
                           headers={"Authorization": "Bearer test-human-token"},
                           json={"workspace_id": "api-workspace", "name": "API Workspace"})
    assert response.status_code == 200
    insecure = TestClient(app, base_url="http://testserver")
    response = insecure.post("/security/workspaces",
                             headers={"Authorization": "Bearer test-human-token"},
                             json={"workspace_id": "bad", "name": "No TLS"})
    assert response.status_code == 400


def test_worker_token_provider_uses_client_credentials_and_caches_short_lived_token():
    class TokenHttp:
        def __init__(self):
            self.posts = 0
        def get(self, url, timeout):
            return _Response({"token_endpoint": "https://id.example.test/token"})
        def post(self, url, timeout, data):
            self.posts += 1
            assert data["grant_type"] == "client_credentials"
            return _Response({"access_token": "signed-worker-token", "expires_in": 300})
    http = TokenHttp()
    provider = KeycloakWorkerTokenProvider(
        "https://id.example.test/realms/voice", "voiceassistant-scanner-worker", "secret-for-test", http=http
    )
    assert provider.get_token() == "signed-worker-token"
    assert provider.get_token() == "signed-worker-token"
    assert http.posts == 1


def test_oidc_rejects_discovery_issuer_mismatch():
    issuer = "https://id.example.test/realms/voice"
    verifier = KeycloakOIDCVerifier(
        OIDCSettings(issuer, "voice-api", "voice-mobile"),
        http=_Http({"issuer": "https://attacker.test", "jwks_uri": "https://attacker.test/keys"}),
    )
    with pytest.raises(IdentityError, match="issuer mismatch"):
        verifier.verify("signed.jwt")


def test_normalizers_remove_secret_material_from_gitleaks_output():
    raw = json.dumps([{
        "RuleID": "aws-access-key", "Description": "AWS key", "File": "config.env",
        "StartLine": 12, "Secret": "AKIA-DO-NOT-STORE", "Match": "token=AKIA-DO-NOT-STORE",
        "Fingerprint": "abc123",
    }]).encode()
    finding = normalize_findings("gitleaks", raw)[0]
    assert finding["line"] == 12
    assert "Secret" not in finding and "Match" not in finding
    assert "AKIA-DO-NOT-STORE" not in json.dumps(finding)


def test_oidc_worker_requires_dedicated_keycloak_service_account(monkeypatch):
    issuer = "https://id.example.test/realms/voice"
    metadata = {"issuer": issuer, "jwks_uri": "https://id.example.test/realms/voice/protocol/openid-connect/certs"}
    class Key:
        key = object()
    class Jwks:
        def __init__(self, *args, **kwargs):
            pass
        def get_signing_key_from_jwt(self, token):
            return Key()
    monkeypatch.setattr("security.oidc_identity.jwt.PyJWKClient", Jwks)
    claims = {
        "iss": issuer, "sub": "service-sub", "aud": "voice-api", "iat": 100, "exp": 9999999999,
        "azp": "voiceassistant-scanner-worker",
        "preferred_username": "service-account-voiceassistant-scanner-worker",
        "resource_access": {"voiceassistant-scanner-worker": {"roles": ["scanner_worker"]}},
    }
    monkeypatch.setattr("security.oidc_identity.jwt.decode", lambda *a, **k: claims)
    verifier = KeycloakOIDCVerifier(OIDCSettings(issuer, "voice-api", "voiceassistant-api"), http=_Http(metadata))
    worker = verifier.verify_worker("signed.jwt", "voiceassistant-scanner-worker")
    assert worker.subject == "service-sub" and "scanner_worker" in worker.roles
    claims["azp"] = "another-client"
    with pytest.raises(IdentityError, match="service account"):
        verifier.verify_worker("signed.jwt", "voiceassistant-scanner-worker")


def test_semgrep_and_trivy_normalizers_produce_common_finding_shape():
    semgrep = normalize_findings("semgrep", json.dumps({
        "results": [{"check_id": "python.lang.security.audit", "path": "a.py",
                     "start": {"line": 7}, "extra": {"severity": "ERROR",
                     "metadata": {"shortDescription": "Unsafe"}}}]
    }).encode())[0]
    assert (semgrep["scanner"], semgrep["severity"], semgrep["line"]) == ("semgrep", "HIGH", 7)
    trivy = normalize_findings("trivy", json.dumps({
        "Results": [{"Target": "requirements.txt",
                     "Vulnerabilities": [{"VulnerabilityID": "CVE-2026-0001",
                                          "Severity": "HIGH", "PkgName": "pkg"}]}]
    }).encode())[0]
    assert trivy["rule_id"] == "CVE-2026-0001" and trivy["severity"] == "HIGH"


def test_docker_worker_runs_networkless_readonly_container_with_pinned_image(tmp_path, monkeypatch):
    rules, cache = tmp_path / "rules", tmp_path / "cache"
    rules.mkdir()
    cache.mkdir()
    (rules / "semgrep.yml").write_text("rules: []", encoding="utf-8")
    images = {name: f"registry.example.test/{name}:stable@sha256:" + "a" * 64
              for name in ("semgrep", "gitleaks", "trivy")}
    worker = DockerScannerWorker(images, rules_dir=rules, trivy_cache_dir=cache)
    captured = {}
    class Process:
        def __init__(self):
            self.stdout = io.BytesIO(b'{"results": []}')
        def wait(self, timeout=None):
            return 0
        def kill(self):
            raise AssertionError("successful scan must not be killed")
    def popen(command, **kwargs):
        captured["command"] = command
        return Process()
    monkeypatch.setattr("security.scanner_worker.subprocess.Popen", popen)
    result = worker.run("semgrep", tmp_path, authorization_check=lambda: True)
    command = captured["command"]
    assert result.findings == ()
    assert "--network" in command and command[command.index("--network") + 1] == "none"
    assert "--read-only" in command and "--cap-drop" in command and "ALL" in command
    assert "--pull=never" in command and "--name" in command
    assert images["semgrep"] in command


def test_docker_worker_stops_daemon_container_when_authorization_is_revoked(tmp_path, monkeypatch):
    rules, cache = tmp_path / "rules", tmp_path / "cache"
    rules.mkdir()
    cache.mkdir()
    (rules / "semgrep.yml").write_text("rules: []", encoding="utf-8")
    images = {name: f"registry.example.test/{name}:stable@sha256:" + "b" * 64
              for name in ("semgrep", "gitleaks", "trivy")}
    worker = DockerScannerWorker(images, rules_dir=rules, trivy_cache_dir=cache)
    captured, stops = {}, []
    class Process:
        def __init__(self):
            self.stdout = io.BytesIO(b'{"results": []}')
        def wait(self, timeout=None):
            return 137
        def kill(self):
            return None
    def popen(command, **kwargs):
        captured["command"] = command
        return Process()
    def run(command, **kwargs):
        stops.append(command)
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr("security.scanner_worker.subprocess.Popen", popen)
    monkeypatch.setattr("security.scanner_worker.subprocess.run", run)
    with pytest.raises(ScannerExecutionError, match="revoked"):
        worker.run("semgrep", tmp_path, authorization_check=lambda: False)
    name = captured["command"][captured["command"].index("--name") + 1]
    assert [worker.docker_binary, "stop", "--time", "2", name] in stops
    assert [worker.docker_binary, "rm", "--force", name] in stops


def test_docker_worker_requires_digest_pinned_images_and_offline_assets(tmp_path):
    rules = tmp_path / "rules"
    cache = tmp_path / "trivy-cache"
    rules.mkdir()
    cache.mkdir()
    (rules / "semgrep.yml").write_text("rules: []", encoding="utf-8")
    images = {name: f"registry.example.test/{name}:stable@sha256:" + "a" * 64
              for name in ("semgrep", "gitleaks", "trivy")}
    with pytest.raises(ValueError, match="sha256"):
        DockerScannerWorker({**images, "trivy": "trivy:latest"}, rules_dir=rules, trivy_cache_dir=cache)
    worker = DockerScannerWorker(images, rules_dir=rules, trivy_cache_dir=cache)
    assert worker.timeout_seconds == 900
    with pytest.raises(ScannerExecutionError, match="not registered"):
        worker.run("zap", tmp_path)


def test_workspace_and_approval_read_models_are_workspace_scoped(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    viewer = principal("viewer-2")
    plane.add_member(admin, "workspace-a", viewer, "security_viewer")
    scope = make_scope(repo)
    approval = plane.request_approval(operator, scope, "Approved internal repository assessment")
    workspaces = plane.list_workspaces(viewer)
    assert len(workspaces) == 1
    assert workspaces[0]["workspace_id"] == "workspace-a"
    assert workspaces[0]["role"] == "security_viewer"
    members = plane.list_members(viewer, "workspace-a")
    assert {item["subject"] for item in members} >= {"owner-1", "operator-1", "approver-1", "viewer-2"}
    pending = plane.list_approvals(viewer, "workspace-a", status="pending")
    assert len(pending) == 1
    assert pending[0]["approval_id"] == approval
    assert pending[0]["scope"]["repository_roots"] == [str(repo)]
    assert pending[0]["scope"]["workspace_id"] == "workspace-a"
    assert plane.list_workspaces(principal("outsider")) == []
    with pytest.raises(AuthorizationDenied):
        plane.list_members(principal("outsider"), "workspace-a")
    with pytest.raises(AuthorizationDenied):
        plane.list_approvals(principal("outsider"), "workspace-a")


def test_security_workspace_read_apis_expose_only_authenticated_members(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    viewer = principal("viewer-api")
    plane.add_member(admin, "workspace-a", viewer, "security_viewer")
    scope = make_scope(repo)
    plane.request_approval(operator, scope, "Approved internal repository assessment")

    class FakeVerifier:
        def verify(self, token):
            if token == "viewer-token":
                return viewer
            if token == "admin-token":
                return admin
            if token == "outsider-token":
                return principal("outsider")
            raise IdentityError("invalid token")
        def verify_worker(self, token, client_id):
            raise IdentityError("not a worker")

    app = FastAPI()
    app.include_router(create_security_router(
        verifier=FakeVerifier(), control_plane=plane, worker_client_id="scanner-worker"
    ))
    client = TestClient(app, base_url="https://testserver")
    headers = {"Authorization": "Bearer viewer-token"}
    assert client.get("/security/me", headers=headers).json()["subject"] == "viewer-api"
    assert client.get("/security/workspaces", headers=headers).json()["workspaces"][0]["workspace_id"] == "workspace-a"
    assert len(client.get("/security/workspaces/workspace-a/members", headers=headers).json()["members"]) == 4
    approvals = client.get("/security/workspaces/workspace-a/approvals", headers=headers).json()["approvals"]
    assert len(approvals) == 1
    assert approvals[0]["scope"]["engagement_id"] == "eng-001"
    owner_headers = {"Authorization": "Bearer admin-token"}
    changed = client.post(
        "/security/workspaces/workspace-a/members/viewer-api/role",
        headers=owner_headers, json={"role": "security_operator"},
    )
    assert changed.status_code == 200 and changed.json()["role"] == "security_operator"
    removed = client.post(
        "/security/workspaces/workspace-a/members/viewer-api/remove",
        headers=owner_headers,
    )
    assert removed.status_code == 200 and removed.json()["removed"] is True
    outsider = {"Authorization": "Bearer outsider-token"}
    assert client.get("/security/workspaces", headers=outsider).json()["workspaces"] == []
    assert client.get("/security/workspaces/workspace-a/approvals", headers=outsider).status_code == 403
    denied = client.post(
        "/security/workspaces/workspace-a/members/operator-1/role",
        headers=headers, json={"role": "security_viewer"},
    )
    assert denied.status_code == 403


def test_workspace_owner_can_manage_member_roles_but_cannot_change_or_remove_owner(tmp_path, monkeypatch):
    plane, store, admin, operator, approver, repo = setup_plane(tmp_path, monkeypatch)
    plane.update_member_role(admin, "workspace-a", "operator-1", "security_viewer")
    assert next(m for m in plane.list_members(admin, "workspace-a")
                if m["subject"] == "operator-1")["role"] == "security_viewer"
    with pytest.raises(AuthorizationDenied, match="owner role"):
        plane.update_member_role(admin, "workspace-a", "owner-1", "security_viewer")
    with pytest.raises(AuthorizationDenied, match="owner cannot be removed"):
        plane.remove_member(admin, "workspace-a", "owner-1")
    with pytest.raises(AuthorizationDenied):
        plane.update_member_role(operator, "workspace-a", "approver-1", "security_viewer")
    with pytest.raises(AuthorizationDenied):
        plane.remove_member(operator, "workspace-a", "approver-1")
    assert plane.remove_member(admin, "workspace-a", "operator-1") is True
    assert plane.remove_member(admin, "workspace-a", "operator-1") is False
    with pytest.raises(AuthorizationDenied):
        plane.list_members(operator, "workspace-a")

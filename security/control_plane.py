"""Human-identity-backed workspaces, explicit approvals and fail-closed scan admission."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from agent.storage import atomic_write_json, load_json
from security.engagement_store import SecurityEngagementStore
from security.oidc_identity import HumanPrincipal, WorkerPrincipal
from security.scan_scope import AuthorizedScanScope, ScopeViolation, validate_repository_target


class AuthorizationDenied(PermissionError):
    """The verified principal lacks the required workspace permission."""


class AdmissionDenied(ValueError):
    """A scan cannot be admitted under the current authorization state."""


_ROLE_GRANTS = {
    "security_operator": frozenset({"security_operator", "security_workspace_owner"}),
    "security_approver": frozenset({"security_approver", "security_workspace_owner"}),
    "security_workspace_owner": frozenset({"security_workspace_owner"}),
    "security_viewer": frozenset({"workspace_viewer", "security_viewer", "security_operator",
                                  "security_approver", "security_workspace_owner"}),
}
_ALLOWED_MEMBER_ROLES = frozenset({"workspace_viewer", "security_viewer", "security_operator", "security_approver"})
_SCANNER_TYPES = {"semgrep": "static_code", "gitleaks": "secret_scan", "trivy": "dependency_scan"}
_GENESIS = "0" * 64


def scope_fingerprint(scope: AuthorizedScanScope) -> str:
    payload = {
        "workspace_id": scope.workspace_id, "engagement_id": scope.engagement_id,
        "authorized_by": scope.authorized_by, "authorization_reference": scope.authorization_reference,
        "starts_at": scope.starts_at.astimezone(timezone.utc).isoformat(),
        "expires_at": scope.expires_at.astimezone(timezone.utc).isoformat(),
        "allowed_scan_types": list(scope.allowed_scan_types),
        "allowed_domains": list(scope.allowed_domains), "allowed_networks": list(scope.allowed_networks),
        "repository_roots": list(scope.repository_roots), "allow_production": scope.allow_production,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _event_hash(event: dict) -> str:
    payload = {key: value for key, value in event.items() if key != "event_hash"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _contains_symlink(path: Path) -> bool:
    absolute = Path(os.path.abspath(str(path)))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if current.is_symlink():
            return True
    return False


class _EncryptedControlStore:
    """Encrypted state store with an OS-level lock and tamper-evident audit chain."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def locked(self) -> Iterator[dict]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if _contains_symlink(self.path) or _contains_symlink(self.lock_path):
            raise AdmissionDenied("Control-plane storage must not contain symbolic links")
        with self.lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            elif os.name == "posix":
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            else:
                raise RuntimeError("Control-plane store requires OS file locking")
            try:
                if _contains_symlink(self.path) or _contains_symlink(self.lock_path):
                    raise AdmissionDenied("Control-plane storage path changed to a symbolic link")
                data = load_json(self.path, default={
                    "version": 1, "workspaces": {}, "approvals": {}, "jobs": {}, "events": []
                }, encrypt=True)
                if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
                    raise AdmissionDenied("Control-plane state schema is invalid")
                if not all(isinstance(data.get(key), dict) for key in ("workspaces", "approvals", "jobs")):
                    raise AdmissionDenied("Control-plane collections are invalid")
                if not isinstance(data.get("events"), list):
                    raise AdmissionDenied("Control-plane audit log is invalid")
                previous, seen = _GENESIS, set()
                for event in data["events"]:
                    required = {"event_id", "action", "actor", "object_id", "reason", "occurred_at", "previous_hash", "event_hash"}
                    if not isinstance(event, dict) or set(event) != required:
                        raise AdmissionDenied("Control-plane audit event schema is invalid")
                    if (not all(isinstance(event.get(k), str) for k in required)
                            or not event["event_id"] or event["event_id"] in seen
                            or event["previous_hash"] != previous
                            or event["event_hash"] != _event_hash(event)):
                        raise AdmissionDenied("Control-plane audit chain verification failed")
                    try:
                        timestamp = datetime.fromisoformat(event["occurred_at"])
                        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                            raise ValueError
                    except ValueError as error:
                        raise AdmissionDenied("Control-plane audit timestamp is invalid") from error
                    seen.add(event["event_id"])
                    previous = event["event_hash"]
                yield data
                atomic_write_json(self.path, data, encrypt=True)
            finally:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class SecurityControlPlane:
    """Workspace RBAC, two-person approval, engagement binding and scan admission."""

    def __init__(self, state_path: Path | str, engagement_store: SecurityEngagementStore):
        self._state = _EncryptedControlStore(state_path)
        self._engagements = engagement_store

    @staticmethod
    def _human_subject(principal: HumanPrincipal) -> str:
        if not isinstance(principal, HumanPrincipal) or not principal.subject:
            raise AuthorizationDenied("A verified OIDC human principal is required")
        return principal.subject

    @staticmethod
    def _worker_subject(principal: WorkerPrincipal) -> str:
        if not isinstance(principal, WorkerPrincipal) or "scanner_worker" not in principal.roles:
            raise AuthorizationDenied("A verified scanner service-account principal is required")
        return principal.subject

    @staticmethod
    def _event(data: dict, action: str, actor: str, object_id: str, reason: str = "") -> None:
        previous = data["events"][-1]["event_hash"] if data["events"] else _GENESIS
        event = {
            "event_id": uuid.uuid4().hex, "action": action, "actor": actor,
            "object_id": object_id, "reason": reason[:512],
            "occurred_at": datetime.now(timezone.utc).isoformat(), "previous_hash": previous,
        }
        event["event_hash"] = _event_hash(event)
        data["events"].append(event)

    @staticmethod
    def _member_role(workspace: dict, subject: str) -> str | None:
        member = workspace.get("members", {}).get(subject)
        return member.get("role") if isinstance(member, dict) else None

    def _require(self, workspace: dict, principal: HumanPrincipal, permission: str) -> None:
        subject = self._human_subject(principal)
        if self._member_role(workspace, subject) not in _ROLE_GRANTS[permission]:
            raise AuthorizationDenied(f"Workspace permission {permission} is required")

    def create_workspace(self, principal: HumanPrincipal, workspace_id: str, name: str) -> None:
        subject = self._human_subject(principal)
        if "platform_admin" not in principal.roles:
            raise AuthorizationDenied("platform_admin role is required to create a workspace")
        if not isinstance(workspace_id, str) or not workspace_id.strip() or len(workspace_id) > 128:
            raise ValueError("Workspace ID is invalid")
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise ValueError("Workspace name is invalid")
        with self._state.locked() as data:
            if workspace_id in data["workspaces"]:
                raise ValueError("Workspace already exists")
            data["workspaces"][workspace_id] = {
                "name": name.strip(), "owner_subject": subject,
                "members": {subject: {"role": "security_workspace_owner", "email": principal.email}},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self._event(data, "workspace_created", subject, workspace_id)

    def list_workspaces(self, principal: HumanPrincipal) -> list[dict]:
        """Return only workspaces in which the verified human is a member."""
        subject = self._human_subject(principal)
        with self._state.locked() as data:
            result = []
            for workspace_id, workspace in data["workspaces"].items():
                role = self._member_role(workspace, subject)
                if role is not None:
                    result.append({
                        "workspace_id": workspace_id,
                        "name": workspace["name"],
                        "role": role,
                        "owner": workspace.get("owner_subject") == subject,
                        "created_at": workspace["created_at"],
                        "member_count": len(workspace.get("members", {})),
                    })
            return result

    def list_approvals(self, principal: HumanPrincipal, workspace_id: str,
                       status: str | None = None, limit: int = 100) -> list[dict]:
        """List approval metadata visible to a workspace member; never expose tokens/claims."""
        self._human_subject(principal)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Approval list limit must be between 1 and 200")
        if status not in (None, "pending", "approved", "rejected"):
            raise ValueError("Approval status filter is invalid")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_viewer")
            records = []
            for item in data["approvals"].values():
                if item.get("workspace_id") != workspace_id:
                    continue
                if status is not None and item.get("status") != status:
                    continue
                records.append({key: item[key] for key in (
                    "approval_id", "engagement_id", "requested_by", "requested_email",
                    "justification", "status", "requested_at", "approved_by",
                    "approved_email", "approved_at", "decision_reason", "consumed", "scope",
                ) if key in item})
            return records[-limit:]

    def list_members(self, principal: HumanPrincipal, workspace_id: str) -> list[dict]:
        """Return verified-identity membership metadata to workspace members."""
        self._human_subject(principal)
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_viewer")
            return [
                {"subject": subject, "email": member.get("email", ""), "role": member["role"]}
                for subject, member in workspace.get("members", {}).items()
            ]

    def add_member(self, principal: HumanPrincipal, workspace_id: str,
                   member: HumanPrincipal, role: str) -> None:
        member_subject = self._human_subject(member)
        email = member.email
        if role not in _ALLOWED_MEMBER_ROLES:
            raise ValueError("Workspace membership is invalid")
        if not isinstance(email, str) or "@" not in email or len(email) > 320:
            raise ValueError("Verified member email is required")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise ValueError("Workspace does not exist")
            self._require(workspace, principal, "security_workspace_owner")
            if member_subject == workspace.get("owner_subject"):
                raise ValueError("Workspace owner role cannot be reassigned through member management")
            workspace["members"][member_subject] = {"role": role, "email": email.strip().lower()}
            self._event(data, "workspace_member_added", self._human_subject(principal),
                        f"{workspace_id}:{member_subject}", role)

    def update_member_role(self, principal: HumanPrincipal, workspace_id: str,
                           member_subject: str, role: str) -> None:
        """Allow only the verified workspace owner to change a non-owner member's role."""
        self._human_subject(principal)
        if not isinstance(member_subject, str) or not member_subject.strip() or len(member_subject) > 256:
            raise ValueError("Member subject is invalid")
        if role not in _ALLOWED_MEMBER_ROLES:
            raise ValueError("Workspace membership role is invalid")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_workspace_owner")
            if member_subject == workspace.get("owner_subject"):
                raise AuthorizationDenied("Workspace owner role cannot be changed")
            member = workspace.get("members", {}).get(member_subject)
            if not isinstance(member, dict):
                raise ValueError("Workspace member does not exist")
            previous = member.get("role")
            member["role"] = role
            self._event(data, "workspace_member_role_changed", principal.subject,
                        f"{workspace_id}:{member_subject}", f"{previous}->{role}")

    def remove_member(self, principal: HumanPrincipal, workspace_id: str,
                      member_subject: str) -> bool:
        """Allow only the verified workspace owner to remove a non-owner member."""
        self._human_subject(principal)
        if not isinstance(member_subject, str) or not member_subject.strip() or len(member_subject) > 256:
            raise ValueError("Member subject is invalid")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_workspace_owner")
            if member_subject == workspace.get("owner_subject"):
                raise AuthorizationDenied("Workspace owner cannot be removed")
            if member_subject not in workspace.get("members", {}):
                return False
            del workspace["members"][member_subject]
            self._event(data, "workspace_member_removed", principal.subject,
                        f"{workspace_id}:{member_subject}")
            return True

    def request_approval(self, principal: HumanPrincipal, scope: AuthorizedScanScope,
                         justification: str) -> str:
        self._human_subject(principal)
        if not isinstance(justification, str) or len(justification.strip()) < 12 or len(justification) > 2000:
            raise ValueError("A meaningful approval justification is required")
        fingerprint, approval_id = scope_fingerprint(scope), uuid.uuid4().hex
        with self._state.locked() as data:
            workspace = data["workspaces"].get(scope.workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_operator")
            if scope.authorized_by != principal.subject:
                raise AuthorizationDenied("Scope authorizer must be the authenticated requester")
            data["approvals"][approval_id] = {
                "approval_id": approval_id, "workspace_id": scope.workspace_id,
                "engagement_id": scope.engagement_id, "scope_fingerprint": fingerprint,
                "requested_by": principal.subject, "requested_email": principal.email,
                "scope": {
                    "workspace_id": scope.workspace_id, "engagement_id": scope.engagement_id,
                    "authorization_reference": scope.authorization_reference,
                    "starts_at": scope.starts_at.isoformat(), "expires_at": scope.expires_at.isoformat(),
                    "allowed_scan_types": list(scope.allowed_scan_types),
                    "allowed_domains": list(scope.allowed_domains),
                    "allowed_networks": list(scope.allowed_networks),
                    "repository_roots": list(scope.repository_roots),
                    "allow_production": scope.allow_production,
                },
                "justification": justification.strip(), "status": "pending",
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "approved_by": None, "approved_at": None, "consumed": False,
            }
            self._event(data, "approval_requested", principal.subject, approval_id, justification)
        return approval_id

    def approve(self, principal: HumanPrincipal, approval_id: str, decision_reason: str) -> None:
        self._human_subject(principal)
        if not isinstance(decision_reason, str) or len(decision_reason.strip()) < 8 or len(decision_reason) > 1000:
            raise ValueError("Approval decision reason is required")
        with self._state.locked() as data:
            approval = data["approvals"].get(approval_id)
            if not approval:
                raise ValueError("Approval request does not exist")
            workspace = data["workspaces"].get(approval["workspace_id"])
            self._require(workspace, principal, "security_approver")
            if approval["status"] != "pending":
                raise ValueError("Approval request is not pending")
            if approval["requested_by"] == principal.subject:
                raise AuthorizationDenied("A different human approver is required")
            approval.update({
                "status": "approved", "approved_by": principal.subject,
                "approved_email": principal.email, "approved_at": datetime.now(timezone.utc).isoformat(),
                "decision_reason": decision_reason.strip(),
            })
            self._event(data, "approval_granted", principal.subject, approval_id, decision_reason)

    def reject(self, principal: HumanPrincipal, approval_id: str, reason: str) -> None:
        self._human_subject(principal)
        if not isinstance(reason, str) or len(reason.strip()) < 8 or len(reason) > 1000:
            raise ValueError("Rejection reason is required")
        with self._state.locked() as data:
            approval = data["approvals"].get(approval_id)
            if not approval:
                raise ValueError("Approval request does not exist")
            workspace = data["workspaces"].get(approval["workspace_id"])
            self._require(workspace, principal, "security_approver")
            if approval["status"] != "pending" or approval["requested_by"] == principal.subject:
                raise AuthorizationDenied("Only a different authorized approver can reject a pending request")
            approval.update({"status": "rejected", "approved_by": principal.subject,
                             "decision_reason": reason.strip()})
            self._event(data, "approval_rejected", principal.subject, approval_id, reason)

    def create_engagement(self, principal: HumanPrincipal, scope: AuthorizedScanScope,
                          approval_id: str) -> str:
        self._human_subject(principal)
        fingerprint = scope_fingerprint(scope)
        with self._state.locked() as data:
            workspace = data["workspaces"].get(scope.workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_operator")
            approval = data["approvals"].get(approval_id)
            if not approval or approval["status"] != "approved" or approval["consumed"]:
                raise AdmissionDenied("A current, unused human approval is required")
            if (approval["workspace_id"] != scope.workspace_id or approval["engagement_id"] != scope.engagement_id
                    or approval["scope_fingerprint"] != fingerprint or approval["requested_by"] != principal.subject):
                raise AdmissionDenied("Approval does not match the exact authorization scope")
            if scope.authorized_by != principal.subject:
                raise AdmissionDenied("Engagement authorizer does not match authenticated requester")
            record_id = self._engagements.create(scope)
            approval["consumed"] = True
            approval["engagement_record_id"] = record_id
            self._event(data, "engagement_created", principal.subject, scope.engagement_id, approval_id)
            return record_id

    def revoke_engagement(self, principal: HumanPrincipal, workspace_id: str,
                          engagement_id: str, reason: str) -> bool:
        self._human_subject(principal)
        if not isinstance(reason, str) or len(reason.strip()) < 8 or len(reason) > 2048:
            raise ValueError("Revocation reason is required")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_approver")
            scope = self._engagements.get(engagement_id)
            if scope is None or scope.workspace_id != workspace_id:
                return False
            changed = self._engagements.revoke(engagement_id, actor=principal.subject, reason=reason)
            if changed:
                for job in data["jobs"].values():
                    if job.get("engagement_id") == engagement_id:
                        if job.get("status") == "queued":
                            job["status"] = "blocked"
                        elif job.get("status") == "running":
                            job["status"] = "cancel_requested"
                self._event(data, "engagement_revoked", principal.subject, engagement_id, reason)
            return changed

    def submit_scan(self, principal: HumanPrincipal, *, workspace_id: str, engagement_id: str,
                    approval_id: str, scan_type: str, scanner: str, target: str) -> str:
        self._human_subject(principal)
        if scanner not in _SCANNER_TYPES or _SCANNER_TYPES[scanner] != scan_type:
            raise AdmissionDenied("Scanner is not registered for the requested scan type")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_operator")
            approval = data["approvals"].get(approval_id)
            if not approval or approval["status"] != "approved" or not approval["consumed"]:
                raise AdmissionDenied("Approved engagement evidence is required")
            if approval["workspace_id"] != workspace_id or approval["engagement_id"] != engagement_id:
                raise AdmissionDenied("Approval is not bound to this engagement")
            scope = self._engagements.get(engagement_id)
            if scope is None or scope.workspace_id != workspace_id:
                raise AdmissionDenied("Engagement is revoked, missing or belongs to another workspace")
            if approval["scope_fingerprint"] != scope_fingerprint(scope):
                raise AdmissionDenied("Persisted engagement no longer matches approved scope")
            try:
                validated = validate_repository_target(scope, target, scan_type)
            except ScopeViolation as error:
                raise AdmissionDenied(str(error)) from error
            job_id = uuid.uuid4().hex
            data["jobs"][job_id] = {
                "job_id": job_id, "workspace_id": workspace_id, "engagement_id": engagement_id,
                "approval_id": approval_id, "scan_type": scan_type, "scanner": scanner,
                "target_kind": "repository", "target": str(validated), "status": "queued",
                "submitted_by": principal.subject, "submitted_at": datetime.now(timezone.utc).isoformat(),
            }
            self._event(data, "scan_job_admitted", principal.subject, job_id, scanner)
            return job_id

    def list_jobs(self, principal: HumanPrincipal, workspace_id: str, limit: int = 50) -> list[dict]:
        self._human_subject(principal)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Job list limit must be between 1 and 200")
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_viewer")
            visible = []
            for job in data["jobs"].values():
                if job.get("workspace_id") == workspace_id:
                    visible.append({key: job[key] for key in (
                        "job_id", "engagement_id", "scan_type", "scanner", "status",
                        "submitted_at", "started_at", "finished_at", "evidence_digest",
                    ) if key in job})
            return visible[-limit:]

    def get_job(self, principal: HumanPrincipal, workspace_id: str, job_id: str) -> dict:
        self._human_subject(principal)
        with self._state.locked() as data:
            workspace = data["workspaces"].get(workspace_id)
            if not workspace:
                raise AdmissionDenied("Workspace does not exist")
            self._require(workspace, principal, "security_viewer")
            job = data["jobs"].get(job_id)
            if not job or job.get("workspace_id") != workspace_id:
                raise AdmissionDenied("Scan job was not found in this workspace")
            return {key: job[key] for key in (
                "job_id", "engagement_id", "scan_type", "scanner", "status",
                "submitted_at", "started_at", "finished_at", "evidence_digest",
            ) if key in job}

    def queued_jobs(self, principal: WorkerPrincipal, limit: int = 20) -> list[dict]:
        worker = self._worker_subject(principal)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Queue limit must be between 1 and 100")
        with self._state.locked() as data:
            return [
                {"job_id": job["job_id"], "workspace_id": job["workspace_id"]}
                for job in data["jobs"].values() if job.get("status") == "queued"
            ][:limit]

    def claim_job(self, principal: WorkerPrincipal, job_id: str) -> dict:
        worker = self._worker_subject(principal)
        denied, claimed = False, None
        with self._state.locked() as data:
            job = data["jobs"].get(job_id)
            if not job or job["status"] != "queued":
                raise AdmissionDenied("Scan job is not queued")
            approval = data["approvals"].get(job["approval_id"])
            scope = self._engagements.get(job["engagement_id"])
            if (not approval or approval["status"] != "approved" or not approval["consumed"]
                    or scope is None or scope.workspace_id != job["workspace_id"]
                    or approval["scope_fingerprint"] != scope_fingerprint(scope)):
                job["status"] = "blocked"
                self._event(data, "scan_job_blocked", worker, job_id, "Authorization changed before execution")
                denied = True
            else:
                try:
                    validate_repository_target(scope, job["target"], job["scan_type"])
                except ScopeViolation:
                    job["status"] = "blocked"
                    self._event(data, "scan_job_blocked", worker, job_id, "Target scope failed revalidation")
                    denied = True
                if not denied:
                    job["status"] = "running"
                    job["claimed_by"] = worker
                    job["started_at"] = datetime.now(timezone.utc).isoformat()
                    self._event(data, "scan_job_claimed", worker, job_id)
                    claimed = dict(job)
        if denied or claimed is None:
            raise AdmissionDenied("Authorization expired, revoked or changed before worker claim")
        return claimed

    def job_still_authorized(self, principal: WorkerPrincipal, job_id: str) -> bool:
        worker = self._worker_subject(principal)
        with self._state.locked() as data:
            job = data["jobs"].get(job_id)
            if not job or job.get("status") != "running" or job.get("claimed_by") != worker:
                return False
            approval = data["approvals"].get(job["approval_id"])
            scope = self._engagements.get(job["engagement_id"])
            if (not approval or approval.get("status") != "approved" or not approval.get("consumed")
                    or scope is None or scope.workspace_id != job["workspace_id"]
                    or approval.get("scope_fingerprint") != scope_fingerprint(scope)):
                return False
            try:
                validate_repository_target(scope, job["target"], job["scan_type"])
            except ScopeViolation:
                return False
            return True

    def complete_job(self, principal: WorkerPrincipal, job_id: str, *, succeeded: bool,
                     evidence_digest: str | None = None) -> None:
        worker = self._worker_subject(principal)
        if evidence_digest is not None and (
            not isinstance(evidence_digest, str) or len(evidence_digest) != 64
            or any(c not in "0123456789abcdef" for c in evidence_digest)
        ):
            raise ValueError("Evidence digest must be lowercase SHA-256")
        with self._state.locked() as data:
            job = data["jobs"].get(job_id)
            if not job or job["status"] not in {"running", "cancel_requested"} or job.get("claimed_by") != worker:
                raise AdmissionDenied("Worker does not own an active scan job")
            cancelled = job["status"] == "cancel_requested"
            job["status"] = "cancelled" if cancelled else ("succeeded" if succeeded else "failed")
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            if evidence_digest is not None and not cancelled:
                job["evidence_digest"] = evidence_digest
            action = "scan_job_cancelled" if cancelled else ("scan_job_completed" if succeeded else "scan_job_failed")
            self._event(data, action, worker, job_id)

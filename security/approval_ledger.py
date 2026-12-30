"""Encrypted, workspace-scoped, multi-person approval ledger.

Approval records are independent of OIDC claims. Every decision and consumption
re-checks current workspace RBAC; a requester cannot approve their own request.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json
from security.workspace_authorization import WorkspaceAuthorizationError, WorkspaceAuthorizationStore

_MAX_BYTES = 4 * 1024 * 1024
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ACTION = re.compile(r"^[a-z][a-z0-9_.:-]{2,127}$")
_STATES = frozenset({"pending", "approved", "rejected", "expired", "consumed"})


class ApprovalError(RuntimeError):
    """Approval request is invalid, unauthorized, or in the wrong state."""


class ApprovalLedger:
    """Encrypted approval ledger with one-time, scope-bound consumption."""

    def __init__(self, path: str | Path, workspaces: WorkspaceAuthorizationStore) -> None:
        self.path = Path(path)
        self.workspaces = workspaces
        self._lock = threading.RLock()
        if _has_symlink(self.path):
            raise DataProtectionError("Approval ledger path cannot contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._guard():
            self._read()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            if _has_symlink(self.path) or _has_symlink(lock_path):
                raise DataProtectionError("Approval ledger path is unsafe")
            with lock_path.open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"\\0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                elif os.name == "posix":
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                else:
                    raise ApprovalError("Approval ledger requires OS file locking")
                try:
                    if _has_symlink(self.path) or _has_symlink(lock_path):
                        raise DataProtectionError("Approval ledger path changed")
                    yield
                finally:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, Any]:
        if _has_symlink(self.path) or (self.path.exists() and self.path.stat().st_size > _MAX_BYTES):
            raise ApprovalError("Approval ledger is unavailable")
        doc = load_json(self.path, default={"version": 1, "requests": {}}, encrypt=True)
        if (not isinstance(doc, dict) or set(doc) != {"version", "requests"}
                or doc.get("version") != 1 or not isinstance(doc.get("requests"), dict)):
            raise ApprovalError("Approval ledger is malformed")
        return doc

    def _write(self, doc: dict[str, Any]) -> None:
        atomic_write_json(self.path, doc, indent=2, ensure_ascii=False, encrypt=True)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _parse_time(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError) as error:
            raise ApprovalError("Approval timestamp is invalid") from error

    def create_request(
        self, *, issuer: str, subject: str, workspace_id: str, action: str,
        target: str, required_permission: str, required_approvals: int = 2,
        ttl_seconds: int = 900,
    ) -> dict[str, Any]:
        actor = self.workspaces.actor_id(issuer, subject)
        if not isinstance(action, str) or not _ACTION.fullmatch(action):
            raise ValueError("Action must be a stable lowercase action identifier")
        if not isinstance(target, str) or not target.strip() or len(target) > 2048:
            raise ValueError("Target must contain 1 to 2048 characters")
        if not isinstance(required_approvals, int) or isinstance(required_approvals, bool) or not 1 <= required_approvals <= 3:
            raise ValueError("required_approvals must be between 1 and 3")
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 3600:
            raise ValueError("ttl_seconds must be between 60 and 3600")
        try:
            self.workspaces.authorize(issuer=issuer, subject=subject, workspace_id=workspace_id,
                                      permission=required_permission)
        except WorkspaceAuthorizationError as error:
            raise ApprovalError("Requester is not authorized for the requested action") from error
        now = self._now()
        request_id = uuid.uuid4().hex
        record = {
            "id": request_id, "workspace_id": workspace_id, "action": action,
            "target_sha256": hashlib.sha256(target.encode("utf-8")).hexdigest(),
            "required_permission": required_permission, "requester_actor_id": actor,
            "required_approvals": required_approvals, "approvals": [],
            "state": "pending", "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
            "consumed_at": None, "consumed_by_actor_id": None,
        }
        with self._guard():
            doc = self._read()
            doc["requests"][request_id] = record
            self._write(doc)
        return self._public(record)

    def decide(
        self, *, issuer: str, subject: str, request_id: str, decision: str,
        comment: str = "",
    ) -> dict[str, Any]:
        actor = self.workspaces.actor_id(issuer, subject)
        if not _ID.fullmatch(request_id or "") or decision not in {"approve", "reject"}:
            raise ValueError("A valid request ID and approve/reject decision are required")
        if not isinstance(comment, str) or len(comment) > 500:
            raise ValueError("Approval comment cannot exceed 500 characters")
        with self._guard():
            doc = self._read()
            record = doc["requests"].get(request_id)
            if not record:
                raise ApprovalError("Approval request not found")
            self._current_workspace_access(issuer, subject, record, "security.approvals.decide")
            if record["state"] != "pending":
                raise ApprovalError("Approval request is no longer pending")
            if self._now() >= self._parse_time(record["expires_at"]):
                record["state"] = "expired"
                self._write(doc)
                raise ApprovalError("Approval request has expired")
            if actor == record["requester_actor_id"]:
                raise ApprovalError("Requester cannot approve or reject their own request")
            if any(item["actor_id"] == actor for item in record["approvals"]):
                raise ApprovalError("This approver has already decided this request")
            record["approvals"].append({
                "actor_id": actor, "decision": decision, "comment": comment.strip(),
                "decided_at": self._now().isoformat(),
            })
            if decision == "reject":
                record["state"] = "rejected"
            elif sum(item["decision"] == "approve" for item in record["approvals"]) >= record["required_approvals"]:
                record["state"] = "approved"
            self._write(doc)
            return self._public(record)

    def consume(
        self, *, issuer: str, subject: str, request_id: str, workspace_id: str,
        action: str, target: str,
    ) -> dict[str, Any]:
        actor = self.workspaces.actor_id(issuer, subject)
        if not _ID.fullmatch(request_id or "") or not isinstance(target, str):
            raise ApprovalError("Approval request or target is invalid")
        with self._guard():
            doc = self._read()
            record = doc["requests"].get(request_id)
            if not record:
                raise ApprovalError("Approval request not found")
            self._current_workspace_access(issuer, subject, record, record["required_permission"])
            if record["workspace_id"] != workspace_id or record["action"] != action:
                raise ApprovalError("Approval scope does not match this operation")
            target_hash = hashlib.sha256(target.encode("utf-8")).hexdigest()
            if record["target_sha256"] != target_hash:
                raise ApprovalError("Approval target does not match this operation")
            if self._now() >= self._parse_time(record["expires_at"]):
                if record["state"] == "pending":
                    record["state"] = "expired"
                    self._write(doc)
                raise ApprovalError("Approval request has expired")
            if record["state"] != "approved":
                raise ApprovalError("A fully approved, unused request is required")
            record["state"] = "consumed"
            record["consumed_at"] = self._now().isoformat()
            record["consumed_by_actor_id"] = actor
            self._write(doc)
            return self._public(record)

    def get_request(self, *, issuer: str, subject: str, request_id: str) -> dict[str, Any]:
        with self._guard():
            doc = self._read()
            record = doc["requests"].get(request_id)
            if not record:
                raise ApprovalError("Approval request not found")
            self._current_workspace_access(issuer, subject, record, "security.approvals.read")
            return self._public(record)

    def list_requests(self, *, issuer: str, subject: str, workspace_id: str,
                      state: str | None = None) -> list[dict[str, Any]]:
        """List a workspace's approval requests for a reader with approvals.read.

        Authorization is checked against the named workspace, and only requests that
        belong to it are returned, so this never discloses another workspace's requests.
        """
        if state is not None and state not in _STATES:
            raise ValueError("Unknown approval state filter")
        with self._guard():
            doc = self._read()
            try:
                self.workspaces.authorize(issuer=issuer, subject=subject,
                    workspace_id=workspace_id, permission="security.approvals.read")
            except WorkspaceAuthorizationError as error:
                raise ApprovalError("Current workspace authorization is required") from error
            records = [self._public(record) for record in doc["requests"].values()
                       if record["workspace_id"] == workspace_id
                       and (state is None or record["state"] == state)]
        records.sort(key=lambda record: record["created_at"], reverse=True)
        return records

    def _current_workspace_access(self, issuer: str, subject: str, record: dict[str, Any], permission: str) -> None:
        try:
            self.workspaces.authorize(issuer=issuer, subject=subject,
                                      workspace_id=record["workspace_id"], permission=permission)
        except WorkspaceAuthorizationError as error:
            raise ApprovalError("Current workspace authorization is required") from error

    @staticmethod
    def _public(record: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in record.items() if key != "target_sha256"} | {
            "target_fingerprint": record["target_sha256"][:16]
        }


def _has_symlink(path: Path) -> bool:
    current = path
    while True:
        if current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent

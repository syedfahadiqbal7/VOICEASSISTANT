"""Fail-closed, approval-gated scanner job admission and isolated dispatch.

Scanner definitions are operator-provisioned and immutable for a process lifetime.
Jobs are only executable through an injected isolation executor; there is no
same-user subprocess fallback.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Protocol

from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json
from security.approval_ledger import ApprovalError, ApprovalLedger
from security.workspace_authorization import WorkspaceAuthorizationError, WorkspaceAuthorizationStore

_MAX_QUEUE_BYTES = 8 * 1024 * 1024
_MAX_RESULT_BYTES = 256 * 1024
_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+ -]{0,2047}$")
_SCANNER_ID = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")


class ScannerAdmissionError(RuntimeError):
    """Scanner request denied, invalid, or unavailable."""


@dataclass(frozen=True)
class ScannerDefinition:
    scanner_id: str
    entry: Path
    sha256: str
    class_name: str
    tool_name: str
    timeout_seconds: int = 60

    def validate(self) -> None:
        if not isinstance(self.scanner_id, str) or not _SCANNER_ID.fullmatch(self.scanner_id):
            raise ValueError("Scanner ID is invalid")
        if not isinstance(self.class_name, str) or not self.class_name.isidentifier():
            raise ValueError("Scanner class name is invalid")
        if not isinstance(self.tool_name, str) or not _SCANNER_ID.fullmatch(self.tool_name):
            raise ValueError("Scanner tool name is invalid")
        if (not isinstance(self.sha256, str) or len(self.sha256) != 64
                or any(c not in "0123456789abcdef" for c in self.sha256.lower())):
            raise ValueError("Scanner digest must be SHA-256")
        if (not isinstance(self.timeout_seconds, int) or isinstance(self.timeout_seconds, bool)
                or not 1 <= self.timeout_seconds <= 120):
            raise ValueError("Scanner timeout must be between 1 and 120 seconds")
        source = Path(self.entry)
        if source.is_symlink() or not source.is_file():
            raise ValueError("Scanner entry must be an existing regular file")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != self.sha256.lower():
            raise ValueError("Scanner definition digest does not match its source")


class ScannerExecutor(Protocol):
    """Executor contract; implementations must provide OS-enforced isolation."""

    isolated: bool

    def execute(self, definition: ScannerDefinition, *, workspace_id: str,
                target: str) -> dict[str, Any]: ...


class AppContainerScannerExecutor:
    """Run a registered scanner plugin inside a no-network Windows AppContainer."""

    isolated = True

    def __init__(self, policy: Any) -> None:
        self.policy = policy

    def execute(self, definition: ScannerDefinition, *, workspace_id: str,
                target: str) -> dict[str, Any]:
        if os.name != "nt":
            raise ScannerAdmissionError("Windows AppContainer isolation is unavailable")
        definition.validate()
        if self.policy is None:
            raise ScannerAdmissionError("Scanner host policy is unavailable")
        from agent.appcontainer_plugin_runner import AppContainerPluginRunner
        response = AppContainerPluginRunner(self.policy).execute(
            entry=definition.entry,
            sha256=definition.sha256,
            class_name=definition.class_name,
            tool_name=definition.tool_name,
            arguments={"workspace_id": workspace_id, "target": target},
            permissions=["filesystem:read"],
            timeout_seconds=definition.timeout_seconds,
            mode="execute",
        )
        if not isinstance(response, dict) or response.get("ok") is not True:
            code = response.get("error_code", "isolated_worker_failed") if isinstance(response, dict) else "invalid_worker_response"
            raise ScannerAdmissionError(f"Isolated scanner failed: {str(code)[:80]}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise ScannerAdmissionError("Isolated scanner returned an invalid result")
        return result


class ScannerJobService:
    """Encrypted queue with approval consumption, RBAC rechecks, and isolated dispatch."""

    def __init__(self, path: str | Path, workspaces: WorkspaceAuthorizationStore,
                 approvals: ApprovalLedger, definitions: list[ScannerDefinition],
                 executor: ScannerExecutor | None) -> None:
        self.path = Path(path)
        self.workspaces = workspaces
        self.approvals = approvals
        self.executor = executor
        self._lock = threading.RLock()
        self.definitions: dict[str, ScannerDefinition] = {}
        for definition in definitions:
            definition.validate()
            if definition.scanner_id in self.definitions:
                raise ValueError("Duplicate scanner ID")
            self.definitions[definition.scanner_id] = definition
        if executor is not None and getattr(executor, "isolated", False) is not True:
            raise ValueError("Scanner executor must explicitly guarantee OS isolation")
        if _has_symlink(self.path):
            raise DataProtectionError("Scanner queue path cannot contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._guard():
            self._read()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            if _has_symlink(self.path) or _has_symlink(lock_path):
                raise DataProtectionError("Scanner queue path is unsafe")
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
                    raise ScannerAdmissionError("Scanner queue requires OS file locking")
                try:
                    if _has_symlink(self.path) or _has_symlink(lock_path):
                        raise DataProtectionError("Scanner queue path changed")
                    yield
                finally:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, Any]:
        if _has_symlink(self.path) or (self.path.exists() and self.path.stat().st_size > _MAX_QUEUE_BYTES):
            raise ScannerAdmissionError("Scanner queue is unavailable")
        doc = load_json(self.path, default={"version": 1, "jobs": {}}, encrypt=True)
        if (not isinstance(doc, dict) or set(doc) != {"version", "jobs"}
                or doc.get("version") != 1 or not isinstance(doc.get("jobs"), dict)):
            raise ScannerAdmissionError("Scanner queue is malformed")
        return doc

    def _write(self, doc: dict[str, Any]) -> None:
        atomic_write_json(self.path, doc, indent=2, ensure_ascii=False, encrypt=True)

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in job.items()
                if key not in {"issuer", "subject", "target"}}

    def submit(self, *, issuer: str, subject: str, workspace_id: str,
               scanner_id: str, target: str, approval_id: str) -> dict[str, Any]:
        if self.executor is None or getattr(self.executor, "isolated", False) is not True:
            raise ScannerAdmissionError("No approved isolated scanner executor is configured")
        definition = self.definitions.get(scanner_id)
        if definition is None:
            raise ScannerAdmissionError("Scanner is not registered")
        definition.validate()
        if not isinstance(target, str) or not target.strip() or not _TARGET.fullmatch(target):
            raise ValueError("Scanner target is invalid")
        try:
            self.workspaces.authorize(issuer=issuer, subject=subject,
                workspace_id=workspace_id, permission="scanner.jobs.submit")
        except WorkspaceAuthorizationError as error:
            raise ScannerAdmissionError("Workspace scanner permission is required") from error
        action = "scanner.scan.execute"
        # Approval is consumed before queue persistence. A persistence failure can
        # waste an approval, but can never enqueue an unapproved job.
        self.approvals.consume(issuer=issuer, subject=subject, request_id=approval_id,
            workspace_id=workspace_id, action=action, target=target)
        now = datetime.now(timezone.utc)
        job = {
            "job_id": uuid.uuid4().hex, "workspace_id": workspace_id,
            "scanner_id": scanner_id, "target": target, "issuer": issuer, "subject": subject,
            "submitted_by_actor_id": self.workspaces.actor_id(issuer, subject),
            "status": "queued", "created_at": now.isoformat(),
            "updated_at": now.isoformat(), "lease_expires_at": None,
            "result": None, "error_code": None,
        }
        with self._guard():
            doc = self._read()
            if len(doc["jobs"]) >= 10000:
                raise ScannerAdmissionError("Scanner queue capacity reached")
            doc["jobs"][job["job_id"]] = job
            self._write(doc)
        return self._public(job)

    def get_job(self, *, issuer: str, subject: str, job_id: str) -> dict[str, Any]:
        with self._guard():
            doc = self._read()
            job = doc["jobs"].get(job_id)
            if not job:
                raise ScannerAdmissionError("Scanner job not found")
            try:
                self.workspaces.authorize(issuer=issuer, subject=subject,
                    workspace_id=job["workspace_id"], permission="scanner.jobs.read")
            except WorkspaceAuthorizationError as error:
                raise ScannerAdmissionError("Workspace scanner read permission is required") from error
            return self._public(job)

    def run_next(self, *, lease_seconds: int = 180) -> dict[str, Any] | None:
        """Claim and execute one job; a missing or non-isolated executor fails closed."""
        if self.executor is None or getattr(self.executor, "isolated", False) is not True:
            raise ScannerAdmissionError("No approved isolated scanner executor is configured")
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or not 30 <= lease_seconds <= 600:
            raise ValueError("Lease must be between 30 and 600 seconds")
        now = datetime.now(timezone.utc)
        with self._guard():
            doc = self._read()
            candidates = sorted(doc["jobs"].values(), key=lambda item: item["created_at"])
            job = next((item for item in candidates if item["status"] == "queued"), None)
            if job is None:
                # Reclaim a worker lease only after expiry. A crash can never
                # leave a job permanently marked running.
                job = next((item for item in candidates if item["status"] == "running"
                    and item.get("lease_expires_at")
                    and _parse_time(item["lease_expires_at"]) <= now), None)
            if job is None:
                return None
            try:
                self.workspaces.authorize(issuer=job["issuer"], subject=job["subject"],
                    workspace_id=job["workspace_id"], permission="scanner.jobs.submit")
            except WorkspaceAuthorizationError:
                job["status"] = "cancelled"
                job["error_code"] = "submitter_authorization_revoked"
                job["updated_at"] = now.isoformat()
                self._write(doc)
                return self._public(job)
            job["status"] = "running"
            job["lease_expires_at"] = (now + timedelta(seconds=lease_seconds)).isoformat()
            job["updated_at"] = now.isoformat()
            self._write(doc)
            claimed = dict(job)
        definition = self.definitions.get(claimed["scanner_id"])
        try:
            if definition is None:
                raise ScannerAdmissionError("Scanner definition is no longer registered")
            result = self.executor.execute(definition, workspace_id=claimed["workspace_id"],
                                           target=claimed["target"])
            encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > _MAX_RESULT_BYTES:
                raise ScannerAdmissionError("Scanner result exceeded the configured size limit")
            safe_result = json.loads(encoded.decode("utf-8"))
            status, error_code = "completed", None
        except Exception as error:
            safe_result = None
            status = "failed"
            error_code = type(error).__name__[:80]
        with self._guard():
            doc = self._read()
            current = doc["jobs"].get(claimed["job_id"])
            # Do not overwrite a newer lease/state if another worker reclaimed it.
            if current and current.get("status") == "running" and current.get("lease_expires_at") == claimed["lease_expires_at"]:
                current["status"] = status
                current["result"] = safe_result
                current["error_code"] = error_code
                current["lease_expires_at"] = None
                current["updated_at"] = datetime.now(timezone.utc).isoformat()
                self._write(doc)
                return self._public(current)
            return self._public(current) if current else None


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError) as error:
        raise ScannerAdmissionError("Scanner job timestamp is invalid") from error


def _has_symlink(path: Path) -> bool:
    current = path
    while True:
        if current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent

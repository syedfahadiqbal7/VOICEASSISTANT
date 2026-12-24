"""Encrypted human identity, workspace membership, and deny-by-default RBAC.

OIDC claims establish an actor; this store is the sole source of workspace roles.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json

STORE_FILE = Path(BASE_DIR) / "history" / "workspace_authorization.json"
_MAX_STORE_BYTES = 4 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ROLES = frozenset({"owner", "admin", "security_admin", "operator", "viewer"})
_PERMISSIONS = {
    "owner": frozenset({"workspace.read", "workspace.members.read", "workspace.members.manage",
        "workspace.settings.manage", "security.approvals.read", "security.approvals.decide",
        "scanner.jobs.submit", "scanner.jobs.read", "scanner.jobs.cancel",
        "crm.read", "crm.write", "crm.sync", "marketing.read", "marketing.write", "marketing.send"}),
    "admin": frozenset({"workspace.read", "workspace.members.read", "workspace.members.manage",
        "workspace.settings.manage", "security.approvals.read", "security.approvals.decide",
        "scanner.jobs.submit", "scanner.jobs.read", "scanner.jobs.cancel",
        "crm.read", "crm.write", "crm.sync", "marketing.read", "marketing.write", "marketing.send"}),
    "security_admin": frozenset({"workspace.read", "workspace.members.read",
        "security.approvals.read", "security.approvals.decide",
        "scanner.jobs.submit", "scanner.jobs.read", "scanner.jobs.cancel"}),
    "operator": frozenset({"workspace.read", "scanner.jobs.submit", "scanner.jobs.read",
        "crm.read", "crm.write", "marketing.read", "marketing.write"}),
    "viewer": frozenset({"workspace.read", "workspace.members.read", "scanner.jobs.read",
        "crm.read", "marketing.read"}),
}


class WorkspaceAuthorizationError(RuntimeError):
    """Workspace membership or permission check failed."""


class WorkspaceAuthorizationStore:
    """Encrypted local workspace directory with process-safe updates."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or STORE_FILE)
        self._lock = threading.RLock()
        if _has_symlink(self.path):
            raise DataProtectionError("Workspace authorization path cannot contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._guard():
            self._read()

    @staticmethod
    def actor_id(issuer: str, subject: str) -> str:
        if not isinstance(issuer, str) or not issuer.startswith("https://") or len(issuer) > 2048:
            raise WorkspaceAuthorizationError("A verified OIDC issuer is required")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 512:
            raise WorkspaceAuthorizationError("A verified OIDC subject is required")
        return hashlib.sha256((issuer + "\0" + subject).encode("utf-8")).hexdigest()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            if _has_symlink(self.path) or _has_symlink(lock_path):
                raise DataProtectionError("Workspace authorization store path is unsafe")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"\0"); handle.flush()
                    handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                elif os.name == "posix":
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                else:
                    raise WorkspaceAuthorizationError("Workspace store requires OS file locking")
                try:
                    if _has_symlink(self.path) or _has_symlink(lock_path):
                        raise DataProtectionError("Workspace authorization path changed")
                    yield
                finally:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, Any]:
        if _has_symlink(self.path) or (self.path.exists() and self.path.stat().st_size > _MAX_STORE_BYTES):
            raise WorkspaceAuthorizationError("Workspace authorization store is unavailable")
        doc = load_json(self.path, default={"version": 1, "workspaces": {}, "audit": []}, encrypt=True)
        if (not isinstance(doc, dict) or set(doc) != {"version", "workspaces", "audit"}
                or doc.get("version") != 1 or not isinstance(doc.get("workspaces"), dict)
                or not isinstance(doc.get("audit"), list)):
            raise WorkspaceAuthorizationError("Workspace authorization store is malformed")
        return doc

    def _write(self, doc: dict[str, Any]) -> None:
        atomic_write_json(self.path, doc, indent=2, ensure_ascii=False, encrypt=True)

    @staticmethod
    def _audit(doc: dict[str, Any], actor: str, workspace: str, action: str, target: str = "") -> None:
        doc["audit"].append({"id": uuid.uuid4().hex, "actor_id": actor, "workspace_id": workspace,
            "action": action, "target_actor_id": target,
            "created_at": datetime.now(timezone.utc).isoformat()})
        doc["audit"] = doc["audit"][-10000:]

    def create_workspace(self, *, issuer: str, subject: str, name: str) -> dict[str, str]:
        actor = self.actor_id(issuer, subject)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Workspace name must contain 1 to 120 characters")
        workspace_id = uuid.uuid4().hex
        with self._guard():
            doc = self._read()
            doc["workspaces"][workspace_id] = {
                "id": workspace_id, "name": name.strip(), "created_by": actor,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "members": {actor: {"issuer": issuer, "subject": subject, "role": "owner",
                    "status": "active", "created_at": datetime.now(timezone.utc).isoformat()}},
            }
            self._audit(doc, actor, workspace_id, "workspace.created")
            self._write(doc)
        return {"workspace_id": workspace_id, "name": name.strip(), "role": "owner"}

    def _authorize_doc(self, doc: dict[str, Any], workspace_id: str, actor: str, permission: str) -> dict[str, Any]:
        if not _valid_id(workspace_id) or not isinstance(permission, str) or permission not in {
            p for values in _PERMISSIONS.values() for p in values
        }:
            raise WorkspaceAuthorizationError("Workspace or permission is invalid")
        workspace = doc["workspaces"].get(workspace_id)
        member = workspace and workspace["members"].get(actor)
        if not member or member.get("status") != "active":
            raise WorkspaceAuthorizationError("Active workspace membership is required")
        if permission not in _PERMISSIONS.get(member.get("role"), frozenset()):
            raise WorkspaceAuthorizationError("Workspace permission denied")
        return workspace

    def authorize(self, *, issuer: str, subject: str, workspace_id: str, permission: str) -> bool:
        actor = self.actor_id(issuer, subject)
        with self._guard():
            doc = self._read()
            self._authorize_doc(doc, workspace_id, actor, permission)
        return True

    def authorize_actor(self, *, actor_id: str, workspace_id: str, permission: str) -> bool:
        """Authorize by an already-computed actor id (sha256 of issuer and subject).

        For trusted in-process callers that hold the hashed actor id rather than the
        raw OIDC claims (for example the CRM store's authorization hook). It applies
        the identical deny-by-default membership and permission check as authorize().
        """
        if not _valid_id(actor_id):
            raise WorkspaceAuthorizationError("A valid actor id is required")
        with self._guard():
            doc = self._read()
            self._authorize_doc(doc, workspace_id, actor_id, permission)
        return True

    def list_workspaces(self, *, issuer: str, subject: str) -> list[dict[str, str]]:
        actor = self.actor_id(issuer, subject)
        with self._guard():
            doc = self._read()
            return [{"workspace_id": w["id"], "name": w["name"], "role": w["members"][actor]["role"]}
                for w in doc["workspaces"].values()
                if actor in w["members"] and w["members"][actor].get("status") == "active"]

    def add_member(self, *, issuer: str, subject: str, workspace_id: str,
                   member_issuer: str, member_subject: str, role: str) -> None:
        actor = self.actor_id(issuer, subject)
        target = self.actor_id(member_issuer, member_subject)
        if role not in _ROLES - {"owner"}:
            raise ValueError("Role must be admin, security_admin, operator, or viewer")
        with self._guard():
            doc = self._read()
            workspace = self._authorize_doc(doc, workspace_id, actor, "workspace.members.manage")
            workspace["members"][target] = {"issuer": member_issuer, "subject": member_subject,
                "role": role, "status": "active", "created_at": datetime.now(timezone.utc).isoformat()}
            self._audit(doc, actor, workspace_id, "workspace.member.added", target)
            self._write(doc)

    def remove_member(self, *, issuer: str, subject: str, workspace_id: str,
                      member_issuer: str, member_subject: str) -> None:
        actor = self.actor_id(issuer, subject)
        target = self.actor_id(member_issuer, member_subject)
        with self._guard():
            doc = self._read()
            workspace = self._authorize_doc(doc, workspace_id, actor, "workspace.members.manage")
            member = workspace["members"].get(target)
            if not member or member.get("status") != "active":
                raise WorkspaceAuthorizationError("Active workspace member not found")
            if member.get("role") == "owner" and sum(
                1 for m in workspace["members"].values() if m.get("status") == "active" and m.get("role") == "owner"
            ) <= 1:
                raise WorkspaceAuthorizationError("The last workspace owner cannot be removed")
            member["status"] = "revoked"
            self._audit(doc, actor, workspace_id, "workspace.member.revoked", target)
            self._write(doc)

    def list_audit(self, *, issuer: str, subject: str, workspace_id: str,
                   limit: int = 200) -> list[dict[str, str]]:
        """Read a workspace's membership/lifecycle audit entries, newest first.

        Gated on security.approvals.read (owner, admin, security_admin) and scoped to
        the named workspace, so it never discloses another workspace's audit trail.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        actor = self.actor_id(issuer, subject)
        with self._guard():
            doc = self._read()
            self._authorize_doc(doc, workspace_id, actor, "security.approvals.read")
            entries = [dict(entry) for entry in doc["audit"]
                       if entry.get("workspace_id") == workspace_id]
        entries.sort(key=lambda entry: entry.get("created_at", ""), reverse=True)
        return entries[:limit]

    def list_members(self, *, issuer: str, subject: str, workspace_id: str) -> list[dict[str, str]]:
        actor = self.actor_id(issuer, subject)
        with self._guard():
            doc = self._read()
            workspace = self._authorize_doc(doc, workspace_id, actor, "workspace.members.read")
            return [{"issuer": m["issuer"], "subject": m["subject"], "role": m["role"], "status": m["status"]}
                for m in workspace["members"].values()]
            

def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _has_symlink(path: Path) -> bool:
    current = path
    while True:
        if current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent

"""Encrypted, workspace-isolated normalized scanner evidence."""
from __future__ import annotations

import re
from pathlib import Path
import os

from agent.storage import atomic_write_json, load_json
from security.scanner_worker import ScannerResult


_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _contains_symlink(path: Path) -> bool:
    absolute = Path(os.path.abspath(str(path)))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if current.is_symlink():
            return True
    return False


class EvidenceStore:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _path(self, workspace_id: str, job_id: str) -> Path:
        if not _SAFE_ID.fullmatch(workspace_id or "") or not _SAFE_ID.fullmatch(job_id or ""):
            raise ValueError("Evidence identifiers are invalid")
        if _contains_symlink(self.root):
            raise ValueError("Evidence storage must not use symbolic links")
        self.root.mkdir(parents=True, exist_ok=True)
        workspace = self.root / workspace_id
        workspace.mkdir(parents=True, exist_ok=True)
        if _contains_symlink(workspace):
            raise ValueError("Evidence storage must not use symbolic links")
        return workspace / f"{job_id}.json"

    def save(self, workspace_id: str, job_id: str, result: ScannerResult) -> str:
        path = self._path(workspace_id, job_id)
        if path.exists() or path.is_symlink():
            raise FileExistsError("Evidence for this job already exists")
        payload = {
            "version": 1, "workspace_id": workspace_id, "job_id": job_id,
            "scanner": result.scanner, "exit_code": result.exit_code,
            "evidence_digest": result.evidence_digest,
            "findings": list(result.findings),
        }
        atomic_write_json(path, payload, encrypt=True)
        return result.evidence_digest

    def read(self, workspace_id: str, job_id: str) -> dict:
        path = self._path(workspace_id, job_id)
        if path.is_symlink() or not path.is_file():
            raise ValueError("Evidence file is unavailable or unsafe")
        data = load_json(path, encrypt=True)
        if not isinstance(data, dict) or data.get("workspace_id") != workspace_id or data.get("job_id") != job_id:
            raise ValueError("Evidence record is invalid")
        return data

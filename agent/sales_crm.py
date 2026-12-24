"""Workspace-scoped CRM foundation with encrypted local persistence.

This module is deliberately provider-neutral. Apollo and HubSpot adapters must
map provider records into these workspace-scoped entities; this store does not
perform OAuth or external network calls.
"""
from __future__ import annotations

import copy
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json


CRM_FILE = Path(BASE_DIR) / "history" / "sales_crm.json"
_MAX_STORE_BYTES = 8 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_ALLOWED_PROVIDERS = {"apollo", "hubspot"}
_LEAD_STATUSES = {"new", "qualified", "disqualified", "converted"}
_QUALIFICATION_WEIGHTS = {
    "budget_confirmed": 25,
    "authority_confirmed": 20,
    "need_confirmed": 20,
    "timeline_confirmed": 15,
    "engagement_confirmed": 10,
    "company_fit_confirmed": 10,
}


class SalesCrmError(RuntimeError):
    """Base error for CRM storage and validation failures."""


class WorkspaceAuthorizationError(SalesCrmError):
    """Raised when an actor is not authorized for the requested workspace."""


class DuplicateCrmRecordError(SalesCrmError):
    """Raised when a workspace-scoped unique CRM identity already exists."""


class SalesCrmStore:
    """Encrypted CRM store; every operation requires an authorized workspace actor.

    The authorization callback must consult the application's trusted identity and
    workspace RBAC service. It is intentionally mandatory: this module never
    infers workspace access from a caller-supplied workspace ID.
    """

    def __init__(
        self,
        path: Optional[Path | str] = None,
        *,
        authorize_workspace: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        self.path = Path(path or CRM_FILE)
        self._authorize_workspace = authorize_workspace
        self._lock = threading.RLock()
        if _contains_symlink_component(self.path):
            raise DataProtectionError("CRM store path must not contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if _contains_symlink_component(self.path):
            raise DataProtectionError("CRM store path changed to a symbolic link")
        with self._guard():
            self._read_unlocked()

    def authorize(self, *, workspace_id: str, actor_id: str, action: str) -> None:
        """Verify a workspace permission before a provider call or other side effect."""
        if not isinstance(action, str) or not action.startswith("crm."):
            raise WorkspaceAuthorizationError("Unsupported CRM authorization action")
        self._authorize(workspace_id, actor_id, action)

    def _authorize(self, workspace_id: str, actor_id: str, action: str) -> None:
        if not _valid_id(workspace_id) or not _valid_id(actor_id):
            raise WorkspaceAuthorizationError("A valid workspace and verified actor are required")
        if self._authorize_workspace is None:
            raise WorkspaceAuthorizationError("Workspace authorization service is unavailable")
        try:
            allowed = self._authorize_workspace(workspace_id, actor_id, action)
        except Exception as error:
            raise WorkspaceAuthorizationError("Workspace authorization could not be verified") from error
        if allowed is not True:
            raise WorkspaceAuthorizationError("Actor is not authorized for this workspace operation")

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            with _file_lock(self.path):
                yield

    def _read_unlocked(self) -> dict[str, Any]:
        if _contains_symlink_component(self.path):
            raise DataProtectionError("CRM store path must not contain symbolic links")
        if self.path.exists() and self.path.stat().st_size > _MAX_STORE_BYTES:
            raise SalesCrmError("CRM store exceeds its size limit")
        document = load_json(
            self.path,
            default={"version": 1, "companies": {}, "contacts": {}, "leads": {}},
            encrypt=True,
        )
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or any(not isinstance(document.get(key), dict) for key in ("companies", "contacts", "leads"))
            or set(document) != {"version", "companies", "contacts", "leads"}
        ):
            raise SalesCrmError("CRM store is malformed or has an unsupported version")
        return document

    def _write_unlocked(self, document: dict[str, Any]) -> None:
        atomic_write_json(self.path, document, indent=2, ensure_ascii=False, encrypt=True)

    @staticmethod
    def _external_ids(value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict) or set(value) - _ALLOWED_PROVIDERS or len(value) > 2:
            raise ValueError("external_ids must contain only Apollo/HubSpot identifiers")
        result: dict[str, str] = {}
        for provider, external_id in value.items():
            if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 256:
                raise ValueError("External provider identifiers must be non-empty strings up to 256 characters")
            result[provider] = external_id.strip()
        return result

    @staticmethod
    def _check_external_id_unique(document: dict[str, Any], collection: str, workspace_id: str,
                                  external_ids: dict[str, str], exclude_id: str = "") -> None:
        for record_id, record in document[collection].items():
            if record_id == exclude_id or record.get("workspace_id") != workspace_id:
                continue
            existing = record.get("external_ids", {})
            for provider, external_id in external_ids.items():
                if existing.get(provider) == external_id:
                    raise DuplicateCrmRecordError(
                        f"{collection[:-1].capitalize()} already exists for this {provider} record"
                    )

    def create_company(
        self, *, workspace_id: str, actor_id: str, name: str, domain: str = "",
        source: str = "manual", external_ids: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.company.create")
        name = _required_text(name, "name", 200)
        normalized_domain = _normalize_domain(domain)
        source = _required_text(source, "source", 64)
        external = self._external_ids(external_ids)
        with self._guard():
            document = self._read_unlocked()
            for record in document["companies"].values():
                if record.get("workspace_id") != workspace_id:
                    continue
                if normalized_domain and record.get("normalized_domain") == normalized_domain:
                    raise DuplicateCrmRecordError("Company domain already exists in this workspace")
            self._check_external_id_unique(document, "companies", workspace_id, external)
            now = _utc_now()
            record = {
                "id": uuid.uuid4().hex, "workspace_id": workspace_id, "name": name,
                "domain": normalized_domain, "normalized_domain": normalized_domain,
                "source": source, "external_ids": external, "created_at": now,
                "updated_at": now, "created_by": actor_id,
            }
            document["companies"][record["id"]] = record
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def create_contact(
        self, *, workspace_id: str, actor_id: str, email: str,
        first_name: str = "", last_name: str = "", company_id: str = "",
        title: str = "", source: str = "manual",
        external_ids: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.contact.create")
        email = _required_text(email, "email", 254).casefold()
        if not _EMAIL_RE.fullmatch(email):
            raise ValueError("A valid contact email is required")
        first_name = _optional_text(first_name, "first_name", 100)
        last_name = _optional_text(last_name, "last_name", 100)
        title = _optional_text(title, "title", 160)
        source = _required_text(source, "source", 64)
        external = self._external_ids(external_ids)
        with self._guard():
            document = self._read_unlocked()
            if company_id:
                company = document["companies"].get(company_id)
                if not company or company.get("workspace_id") != workspace_id:
                    raise ValueError("Company does not exist in this workspace")
            for record in document["contacts"].values():
                if record.get("workspace_id") == workspace_id and record.get("normalized_email") == email:
                    raise DuplicateCrmRecordError("Contact email already exists in this workspace")
            self._check_external_id_unique(document, "contacts", workspace_id, external)
            now = _utc_now()
            record = {
                "id": uuid.uuid4().hex, "workspace_id": workspace_id,
                "company_id": company_id or None, "first_name": first_name,
                "last_name": last_name, "email": email, "normalized_email": email,
                "title": title, "source": source, "external_ids": external,
                "created_at": now, "updated_at": now, "created_by": actor_id,
            }
            document["contacts"][record["id"]] = record
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def create_lead(
        self, *, workspace_id: str, actor_id: str, contact_id: str,
        source: str = "manual", status: str = "new",
        qualification: Optional[dict[str, bool]] = None,
        external_ids: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.lead.create")
        source = _required_text(source, "source", 64)
        if status not in _LEAD_STATUSES:
            raise ValueError("Lead status is unsupported")
        external = self._external_ids(external_ids)
        qualification = _validate_qualification({} if qualification is None else qualification)
        with self._guard():
            document = self._read_unlocked()
            contact = document["contacts"].get(contact_id)
            if not contact or contact.get("workspace_id") != workspace_id:
                raise ValueError("Contact does not exist in this workspace")
            self._check_external_id_unique(document, "leads", workspace_id, external)
            score, factors = score_lead(qualification)
            now = _utc_now()
            record = {
                "id": uuid.uuid4().hex, "workspace_id": workspace_id,
                "contact_id": contact_id, "company_id": contact.get("company_id"),
                "source": source, "status": status, "qualification": qualification,
                "score": score, "score_factors": factors, "external_ids": external,
                "created_at": now, "updated_at": now, "created_by": actor_id,
            }
            document["leads"][record["id"]] = record
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def update_lead_qualification(
        self, *, workspace_id: str, actor_id: str, lead_id: str,
        qualification: dict[str, bool],
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "crm.lead.update")
        qualification = _validate_qualification(qualification)
        with self._guard():
            document = self._read_unlocked()
            record = document["leads"].get(lead_id)
            if not record or record.get("workspace_id") != workspace_id:
                raise KeyError("Lead was not found in this workspace")
            score, factors = score_lead(qualification)
            record["qualification"] = qualification
            record["score"] = score
            record["score_factors"] = factors
            record["updated_at"] = _utc_now()
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def list_records(self, *, workspace_id: str, actor_id: str, entity: str) -> list[dict[str, Any]]:
        if entity not in {"companies", "contacts", "leads"}:
            raise ValueError("Unsupported CRM entity")
        self._authorize(workspace_id, actor_id, f"crm.{entity}.read")
        with self._guard():
            document = self._read_unlocked()
            return [
                copy.deepcopy(record)
                for record in document[entity].values()
                if record.get("workspace_id") == workspace_id
            ]


def score_lead(qualification: dict[str, bool]) -> tuple[int, list[dict[str, Any]]]:
    """Return a deterministic 0-100 score and human-readable contributing factors."""
    validated = _validate_qualification(qualification)
    factors = [
        {"factor": key, "points": points, "reason": key.replace("_", " ").removesuffix(" confirmed").capitalize() + " confirmed"}
        for key, points in _QUALIFICATION_WEIGHTS.items()
        if validated.get(key, False)
    ]
    return min(100, sum(item["points"] for item in factors)), factors


def _validate_qualification(value: Any) -> dict[str, bool]:
    if not isinstance(value, dict) or set(value) - set(_QUALIFICATION_WEIGHTS):
        raise ValueError("Qualification contains unsupported factors")
    if any(type(flag) is not bool for flag in value.values()):
        raise ValueError("Qualification factors must be boolean")
    return {key: value.get(key, False) for key in _QUALIFICATION_WEIGHTS}


def _required_text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"{field} must be a non-empty string up to {limit} characters")
    return value.strip()


def _optional_text(value: Any, field: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError(f"{field} must be a string up to {limit} characters")
    return value.strip()


def _normalize_domain(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("domain must be a string")
    normalized = value.strip().casefold().rstrip(".")
    if "://" in normalized or "/" in normalized or not _DOMAIN_RE.fullmatch(normalized):
        raise ValueError("domain must be a hostname without scheme or path")
    return normalized


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _contains_symlink_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(str(path)))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if current.is_symlink():
            return True
    return False


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    if _contains_symlink_component(path) or _contains_symlink_component(lock_path):
        raise DataProtectionError("CRM store and lock paths must not contain symbolic links")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _contains_symlink_component(path) or _contains_symlink_component(lock_path):
        raise DataProtectionError("CRM store path changed to a symbolic link")
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            elif os.name == "posix":
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            else:
                raise RuntimeError("CRM storage requires OS file locking")
            acquired = True
            if _contains_symlink_component(path) or _contains_symlink_component(lock_path):
                raise DataProtectionError("CRM store path changed while acquiring its lock")
            yield
        finally:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

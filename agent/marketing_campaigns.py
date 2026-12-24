"""Workspace-scoped marketing campaign store with encrypted local persistence.

Provider-neutral and offline: this store records campaign content and an
authorized dispatch decision. It performs no external email or marketing-provider
calls, and a ``sent`` status records only that an authorized sender dispatched the
campaign locally — actual delivery is a separate integration and is never implied
or claimed here.

Every operation requires an authorized workspace actor; authorization is delegated
to the application's trusted workspace RBAC via a mandatory callback and is never
inferred from a caller-supplied workspace id.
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


MARKETING_FILE = Path(BASE_DIR) / "history" / "marketing_campaigns.json"
_MAX_STORE_BYTES = 8 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CHANNELS = {"email"}
_STATUSES = {"draft", "sent", "cancelled"}


class MarketingError(RuntimeError):
    """Base error for marketing storage and validation failures."""


class MarketingAuthorizationError(MarketingError):
    """Raised when an actor is not authorized for the requested workspace."""


class MarketingStateError(MarketingError):
    """Raised when a campaign is in the wrong state for the requested change."""


class MarketingCampaignStore:
    """Encrypted campaign store; every operation requires an authorized workspace actor."""

    def __init__(
        self,
        path: Optional[Path | str] = None,
        *,
        authorize_workspace: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        self.path = Path(path or MARKETING_FILE)
        self._authorize_workspace = authorize_workspace
        self._lock = threading.RLock()
        if _contains_symlink_component(self.path):
            raise DataProtectionError("Marketing store path must not contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if _contains_symlink_component(self.path):
            raise DataProtectionError("Marketing store path changed to a symbolic link")
        with self._guard():
            self._read_unlocked()

    def _authorize(self, workspace_id: str, actor_id: str, action: str) -> None:
        if not isinstance(action, str) or not action.startswith("marketing."):
            raise MarketingAuthorizationError("Unsupported marketing authorization action")
        if not _valid_id(workspace_id) or not _valid_id(actor_id):
            raise MarketingAuthorizationError("A valid workspace and verified actor are required")
        if self._authorize_workspace is None:
            raise MarketingAuthorizationError("Workspace authorization service is unavailable")
        try:
            allowed = self._authorize_workspace(workspace_id, actor_id, action)
        except Exception as error:
            raise MarketingAuthorizationError("Workspace authorization could not be verified") from error
        if allowed is not True:
            raise MarketingAuthorizationError("Actor is not authorized for this workspace operation")

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            with _file_lock(self.path):
                yield

    def _read_unlocked(self) -> dict[str, Any]:
        if _contains_symlink_component(self.path):
            raise DataProtectionError("Marketing store path must not contain symbolic links")
        if self.path.exists() and self.path.stat().st_size > _MAX_STORE_BYTES:
            raise MarketingError("Marketing store exceeds its size limit")
        document = load_json(self.path, default={"version": 1, "campaigns": {}}, encrypt=True)
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or not isinstance(document.get("campaigns"), dict)
            or set(document) != {"version", "campaigns"}
        ):
            raise MarketingError("Marketing store is malformed or has an unsupported version")
        return document

    def _write_unlocked(self, document: dict[str, Any]) -> None:
        atomic_write_json(self.path, document, indent=2, ensure_ascii=False, encrypt=True)

    def create_campaign(
        self, *, workspace_id: str, actor_id: str, name: str,
        channel: str = "email", subject: str = "", body: str = "",
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "marketing.campaign.create")
        name = _required_text(name, "name", 200)
        if channel not in _CHANNELS:
            raise ValueError("Unsupported marketing channel")
        subject = _optional_text(subject, "subject", 200)
        body = _optional_text(body, "body", 10000)
        with self._guard():
            document = self._read_unlocked()
            if len(document["campaigns"]) >= 10000:
                raise MarketingError("Marketing store capacity reached")
            now = _utc_now()
            record = {
                "id": uuid.uuid4().hex, "workspace_id": workspace_id, "name": name,
                "channel": channel, "subject": subject, "body": body, "status": "draft",
                "created_at": now, "updated_at": now, "created_by": actor_id,
                "sent_at": None, "sent_by": None,
            }
            document["campaigns"][record["id"]] = record
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def list_campaigns(self, *, workspace_id: str, actor_id: str) -> list[dict[str, Any]]:
        self._authorize(workspace_id, actor_id, "marketing.campaigns.read")
        with self._guard():
            document = self._read_unlocked()
            records = [copy.deepcopy(record) for record in document["campaigns"].values()
                       if record.get("workspace_id") == workspace_id]
        records.sort(key=lambda record: record.get("created_at", ""), reverse=True)
        return records

    def get_campaign(self, *, workspace_id: str, actor_id: str, campaign_id: str) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "marketing.campaigns.read")
        with self._guard():
            document = self._read_unlocked()
            record = document["campaigns"].get(campaign_id)
            if not record or record.get("workspace_id") != workspace_id:
                raise KeyError("Campaign was not found in this workspace")
            return copy.deepcopy(record)

    def update_campaign(
        self, *, workspace_id: str, actor_id: str, campaign_id: str,
        name: Optional[str] = None, subject: Optional[str] = None, body: Optional[str] = None,
    ) -> dict[str, Any]:
        self._authorize(workspace_id, actor_id, "marketing.campaign.update")
        updates: dict[str, str] = {}
        if name is not None:
            updates["name"] = _required_text(name, "name", 200)
        if subject is not None:
            updates["subject"] = _optional_text(subject, "subject", 200)
        if body is not None:
            updates["body"] = _optional_text(body, "body", 10000)
        if not updates:
            raise ValueError("At least one of name, subject, or body must be provided")
        with self._guard():
            document = self._read_unlocked()
            record = document["campaigns"].get(campaign_id)
            if not record or record.get("workspace_id") != workspace_id:
                raise KeyError("Campaign was not found in this workspace")
            if record["status"] != "draft":
                raise MarketingStateError("Only a draft campaign can be edited")
            record.update(updates)
            record["updated_at"] = _utc_now()
            self._write_unlocked(document)
            return copy.deepcopy(record)

    def send_campaign(self, *, workspace_id: str, actor_id: str, campaign_id: str) -> dict[str, Any]:
        """Record an authorized dispatch (draft -> sent). No external delivery occurs."""
        self._authorize(workspace_id, actor_id, "marketing.campaign.send")
        with self._guard():
            document = self._read_unlocked()
            record = document["campaigns"].get(campaign_id)
            if not record or record.get("workspace_id") != workspace_id:
                raise KeyError("Campaign was not found in this workspace")
            if record["status"] != "draft":
                raise MarketingStateError("Only a draft campaign can be sent")
            if not record.get("subject") or not record.get("body"):
                raise MarketingStateError("A campaign requires a subject and body before sending")
            now = _utc_now()
            record["status"] = "sent"
            record["sent_at"] = now
            record["sent_by"] = actor_id
            record["updated_at"] = now
            self._write_unlocked(document)
            return copy.deepcopy(record)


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


def _valid_id(value: Any) -> bool:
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
        raise DataProtectionError("Marketing store and lock paths must not contain symbolic links")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _contains_symlink_component(path) or _contains_symlink_component(lock_path):
        raise DataProtectionError("Marketing store path changed to a symbolic link")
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
                raise RuntimeError("Marketing storage requires OS file locking")
            acquired = True
            if _contains_symlink_component(path) or _contains_symlink_component(lock_path):
                raise DataProtectionError("Marketing store path changed while acquiring its lock")
            yield
        finally:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

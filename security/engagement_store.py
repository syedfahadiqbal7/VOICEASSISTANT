"""Encrypted persistence for explicitly authorized security engagements.

This store retains authorization metadata and revocation history. It does not
authenticate the named authorizer, verify an external approval signature, or
replace network egress enforcement in scanner workers.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from agent.storage import atomic_write_json, load_json
from security.scan_scope import AuthorizedScanScope, _scope_is_active

_LOCK = threading.RLock()
_GENESIS = "0" * 64


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _scope_to_record(scope: AuthorizedScanScope) -> dict:
    return {
        "workspace_id": scope.workspace_id,
        "engagement_id": scope.engagement_id,
        "authorized_by": scope.authorized_by,
        "authorization_reference": scope.authorization_reference,
        "starts_at": _iso(scope.starts_at),
        "expires_at": _iso(scope.expires_at),
        "allowed_scan_types": list(scope.allowed_scan_types),
        "allowed_domains": list(scope.allowed_domains),
        "allowed_networks": list(scope.allowed_networks),
        "repository_roots": list(scope.repository_roots),
        "allow_production": scope.allow_production,
    }


def _record_to_scope(record: dict) -> AuthorizedScanScope:
    try:
        for field in ("allowed_scan_types", "allowed_domains", "allowed_networks", "repository_roots"):
            values = record[field]
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError(f"{field} must be a list of strings")
        return AuthorizedScanScope(
            workspace_id=record["workspace_id"],
            engagement_id=record["engagement_id"],
            authorized_by=record["authorized_by"],
            authorization_reference=record["authorization_reference"],
            starts_at=datetime.fromisoformat(record["starts_at"]),
            expires_at=datetime.fromisoformat(record["expires_at"]),
            allowed_scan_types=tuple(record["allowed_scan_types"]),
            allowed_domains=tuple(record["allowed_domains"]),
            allowed_networks=tuple(record["allowed_networks"]),
            repository_roots=tuple(record["repository_roots"]),
            allow_production=record["allow_production"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Security engagement record is invalid") from error


def _event_hash(event: dict) -> str:
    payload = {key: value for key, value in event.items() if key != "event_hash"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _contains_symlink(path: Path) -> bool:
    absolute = Path(os.path.abspath(str(path)))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if current.is_symlink():
            return True
    return False


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    if _contains_symlink(path):
        raise ValueError("Security engagement store path must not contain symbolic links")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _contains_symlink(path):
        raise ValueError("Security engagement store path changed to a symbolic link")
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\\0")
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
                raise RuntimeError("Security engagement store requires OS file locking")
            acquired = True
            yield
        finally:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class SecurityEngagementStore:
    """Atomic, encrypted engagement records with a verifiable event hash chain."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with _LOCK:
            if _contains_symlink(self.path) or _contains_symlink(self.lock_path):
                raise ValueError("Security engagement store paths must not contain symbolic links")
            with _file_lock(self.lock_path):
                if _contains_symlink(self.path) or _contains_symlink(self.lock_path):
                    raise ValueError("Security engagement store paths changed to symbolic links")
                yield

    def _read(self) -> dict:
        data = load_json(self.path, default={"version": 1, "engagements": [], "events": []}, encrypt=True)
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data.get("version") != 1
            or not isinstance(data.get("engagements"), list)
            or not isinstance(data.get("events"), list)
        ):
            raise ValueError("Security engagement store has an invalid schema")
        previous = _GENESIS
        event_ids: set[str] = set()
        for event in data["events"]:
            if not isinstance(event, dict):
                raise ValueError("Security engagement audit chain is invalid")
            required = {"event_id", "occurred_at", "action", "engagement_id", "actor", "reason", "previous_hash", "event_hash"}
            if set(event) != required or any(not isinstance(event.get(key), str) for key in required):
                raise ValueError("Security engagement audit event is invalid")
            if (
                not event["event_id"] or event["event_id"] in event_ids
                or event["action"] not in {"engagement_created", "engagement_revoked"}
                or not event["engagement_id"] or not event["actor"]
                or event["previous_hash"] != previous
                or len(event["event_hash"]) != 64
            ):
                raise ValueError("Security engagement audit chain is invalid")
            try:
                occurred = datetime.fromisoformat(event["occurred_at"])
                if occurred.tzinfo is None or occurred.utcoffset() is None:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError("Security engagement audit timestamp is invalid")
            expected = _event_hash(event)
            if event["event_hash"] != expected:
                raise ValueError("Security engagement audit chain is invalid")
            event_ids.add(event["event_id"])
            previous = expected

        identifiers: list[str] = []
        record_ids: set[str] = set()
        for item in data["engagements"]:
            if not isinstance(item, dict):
                raise ValueError("Security engagement records are invalid")
            scope = _record_to_scope(item)
            record_id = item.get("record_id")
            created_at = item.get("created_at")
            revoked_at = item.get("revoked_at")
            revoked_by = item.get("revoked_by")
            revocation_reason = item.get("revocation_reason")
            if (
                not isinstance(record_id, str) or not record_id or record_id in record_ids
                or not isinstance(created_at, str)
                or (revoked_at is not None and not isinstance(revoked_at, str))
                or (revoked_by is not None and not isinstance(revoked_by, str))
                or (revocation_reason is not None and not isinstance(revocation_reason, str))
                or ((revoked_at is None) != (revoked_by is None))
                or ((revoked_at is None) != (revocation_reason is None))
            ):
                raise ValueError("Security engagement record metadata is invalid")
            try:
                created = datetime.fromisoformat(created_at)
                if created.tzinfo is None or created.utcoffset() is None:
                    raise ValueError
                if revoked_at is not None:
                    revoked = datetime.fromisoformat(revoked_at)
                    if revoked.tzinfo is None or revoked.utcoffset() is None:
                        raise ValueError
            except (TypeError, ValueError):
                raise ValueError("Security engagement record timestamp is invalid")
            identifiers.append(scope.engagement_id)
            record_ids.add(record_id)
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Security engagement records are duplicated")
        return data

    def _append_event(self, data: dict, action: str, engagement_id: str, actor: str, reason: str = "") -> None:
        previous = data["events"][-1]["event_hash"] if data["events"] else _GENESIS
        event = {
            "event_id": uuid.uuid4().hex,
            "occurred_at": _iso(_utc_now()),
            "action": action,
            "engagement_id": engagement_id,
            "actor": actor,
            "reason": reason,
            "previous_hash": previous,
        }
        event["event_hash"] = _event_hash(event)
        data["events"].append(event)

    def create(self, scope: AuthorizedScanScope, *, now: datetime | None = None) -> str:
        if not isinstance(scope, AuthorizedScanScope):
            raise TypeError("scope must be an AuthorizedScanScope")
        _scope_is_active(scope, now)
        with self._locked():
            data = self._read()
            if any(item["engagement_id"] == scope.engagement_id for item in data["engagements"]):
                raise ValueError("Engagement ID already exists")
            record = _scope_to_record(scope)
            record.update({"record_id": uuid.uuid4().hex, "created_at": _iso(now or _utc_now()), "revoked_at": None, "revoked_by": None, "revocation_reason": None})
            data["engagements"].append(record)
            self._append_event(data, "engagement_created", scope.engagement_id, scope.authorized_by, scope.authorization_reference)
            atomic_write_json(self.path, data, encrypt=True)
            return record["record_id"]

    def get(self, engagement_id: str, *, include_revoked: bool = False) -> AuthorizedScanScope | None:
        with self._locked():
            data = self._read()
            for record in data["engagements"]:
                if record["engagement_id"] == engagement_id:
                    if record["revoked_at"] and not include_revoked:
                        return None
                    return _record_to_scope(record)
        return None

    def list_engagements(self, *, include_revoked: bool = False) -> list[dict]:
        with self._locked():
            data = self._read()
            return [
                {key: value for key, value in record.items() if key not in {"authorization_reference"}}
                for record in data["engagements"]
                if include_revoked or not record.get("revoked_at")
            ]

    def revoke(self, engagement_id: str, *, actor: str, reason: str) -> bool:
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 256:
            raise ValueError("Revocation actor is required")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2048:
            raise ValueError("Revocation reason is required")
        with self._locked():
            data = self._read()
            record = next((item for item in data["engagements"] if item["engagement_id"] == engagement_id), None)
            if record is None or record.get("revoked_at"):
                return False
            record["revoked_at"] = _iso(_utc_now())
            record["revoked_by"] = actor.strip()
            record["revocation_reason"] = reason.strip()
            self._append_event(data, "engagement_revoked", engagement_id, actor.strip(), reason.strip())
            atomic_write_json(self.path, data, encrypt=True)
            return True

    def audit_events(self) -> list[dict]:
        with self._locked():
            return [dict(event) for event in self._read()["events"]]

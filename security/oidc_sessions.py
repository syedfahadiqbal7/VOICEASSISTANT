"""Encrypted server-side storage for opaque human OIDC browser sessions.

Only a SHA-256 digest of the browser cookie is persisted. Session records (including
refresh tokens) are encrypted at rest and are never intended for API serialization.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from contextlib import contextmanager

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json

STORE_FILE = Path(BASE_DIR) / "history" / "oidc_sessions.json"
_MAX_STORE_BYTES = 8 * 1024 * 1024
_MAX_SESSIONS = 10000
_MAX_SESSION_SECONDS = 12 * 60 * 60
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{40,128}$")
_HASH_RE = re.compile(r"^[a-f0-9]{64}$")


class OIDCSessionError(RuntimeError):
    """OIDC browser session storage or validation failed."""


class OIDCSessionReuseError(OIDCSessionError):
    """A stale OIDC refresh token was presented after rotation; session revoked."""


@dataclass(frozen=True)
class OIDCSession:
    issuer: str
    subject: str
    email: str | None
    display_name: str | None
    refresh_token: str | None
    created_at: int
    expires_at: int


def _has_symlink(path: Path) -> bool:
    current = path
    while True:
        if current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent


class OIDCSessionStore:
    """Encrypted, bounded, process-locked session store for trusted API use."""

    def __init__(self, path: str | Path | None = None, *, clock=time.time) -> None:
        self.path = Path(path or STORE_FILE)
        self._clock = clock
        self._lock = threading.RLock()
        if _has_symlink(self.path):
            raise DataProtectionError("OIDC session store path cannot contain symbolic links")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._guard():
            self._read()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            if _has_symlink(self.path) or _has_symlink(lock_path):
                raise DataProtectionError("OIDC session store path is unsafe")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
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
                    raise OIDCSessionError("OIDC session store requires OS file locking")
                try:
                    if _has_symlink(self.path) or _has_symlink(lock_path):
                        raise DataProtectionError("OIDC session store path changed")
                    yield
                finally:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, Any]:
        if (_has_symlink(self.path)
                or (self.path.exists() and self.path.stat().st_size > _MAX_STORE_BYTES)):
            raise OIDCSessionError("OIDC session store is unavailable")
        doc = load_json(self.path, default={"version": 1, "sessions": {}}, encrypt=True)
        if (not isinstance(doc, dict) or set(doc) != {"version", "sessions"}
                or doc.get("version") != 1 or not isinstance(doc.get("sessions"), dict)
                or len(doc["sessions"]) > _MAX_SESSIONS):
            raise OIDCSessionError("OIDC session store is malformed")
        for digest, record in doc["sessions"].items():
            if (not isinstance(digest, str) or not _HASH_RE.fullmatch(digest)
                    or not isinstance(record, dict)
                    or set(record) != {"issuer", "subject", "email", "display_name",
                                       "refresh_token", "created_at", "expires_at"}
                    or not isinstance(record.get("issuer"), str)
                    or not record["issuer"].startswith("https://")
                    or not isinstance(record.get("subject"), str) or not record["subject"]
                    or (record.get("email") is not None and not isinstance(record["email"], str))
                    or (record.get("display_name") is not None and not isinstance(record["display_name"], str))
                    or (record.get("refresh_token") is not None
                        and (not isinstance(record["refresh_token"], str)
                             or not record["refresh_token"] or len(record["refresh_token"]) > 16384))
                    or type(record.get("created_at")) is not int
                    or type(record.get("expires_at")) is not int
                    or record["expires_at"] <= record["created_at"]
                    or record["expires_at"] - record["created_at"] > _MAX_SESSION_SECONDS):
                raise OIDCSessionError("OIDC session store contains an invalid record")
        return doc

    def _write(self, doc: dict[str, Any]) -> None:
        atomic_write_json(self.path, doc, indent=2, ensure_ascii=False, encrypt=True)
        if self.path.stat().st_size > _MAX_STORE_BYTES:
            raise OIDCSessionError("OIDC session store exceeds its storage limit")

    @staticmethod
    def _digest(session_id: str) -> str:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise OIDCSessionError("OIDC session cookie is invalid")
        return hashlib.sha256(session_id.encode("ascii")).hexdigest()

    def _prune(self, doc: dict[str, Any], now: int) -> bool:
        expired = [key for key, value in doc["sessions"].items()
                   if value["expires_at"] <= now]
        for key in expired:
            doc["sessions"].pop(key, None)
        return bool(expired)

    def create_session(self, *, issuer: str, subject: str, email: str | None = None,
                       display_name: str | None = None, refresh_token: str | None = None,
                       lifetime_seconds: int = 8 * 60 * 60) -> tuple[str, OIDCSession]:
        if (not isinstance(issuer, str) or not issuer.startswith("https://") or len(issuer) > 2048
                or not isinstance(subject, str) or not subject.strip() or len(subject) > 512):
            raise OIDCSessionError("Verified OIDC actor identity is invalid")
        if email is not None and (not isinstance(email, str) or len(email) > 254):
            raise OIDCSessionError("OIDC actor email is invalid")
        if display_name is not None and (not isinstance(display_name, str) or len(display_name) > 200):
            raise OIDCSessionError("OIDC actor display name is invalid")
        if refresh_token is not None and (
            not isinstance(refresh_token, str) or not refresh_token or len(refresh_token) > 16384
        ):
            raise OIDCSessionError("OIDC refresh token is invalid")
        if type(lifetime_seconds) is not int or not 60 <= lifetime_seconds <= _MAX_SESSION_SECONDS:
            raise OIDCSessionError("OIDC session lifetime must be between 60 seconds and 12 hours")
        now = int(self._clock())
        session_id = secrets.token_urlsafe(32)
        digest = hashlib.sha256(session_id.encode("ascii")).hexdigest()
        expires = now + lifetime_seconds
        record = {
            "issuer": issuer, "subject": subject, "email": email,
            "display_name": display_name, "refresh_token": refresh_token,
            "created_at": now, "expires_at": expires,
        }
        with self._guard():
            doc = self._read()
            self._prune(doc, now)
            if len(doc["sessions"]) >= _MAX_SESSIONS:
                raise OIDCSessionError("OIDC session capacity reached")
            doc["sessions"][digest] = record
            self._write(doc)
        return session_id, OIDCSession(**record)

    def get_session(self, session_id: str) -> OIDCSession | None:
        digest = self._digest(session_id)
        now = int(self._clock())
        with self._guard():
            doc = self._read()
            record = doc["sessions"].get(digest)
            if record is None:
                return None
            if record["expires_at"] <= now:
                doc["sessions"].pop(digest, None)
                self._write(doc)
                return None
            return OIDCSession(**record)

    def rotate_refresh_token(
        self,
        session_id: str,
        *,
        expected_refresh_token: str,
        new_refresh_token: str,
        extend_seconds: int = 8 * 60 * 60,
    ) -> OIDCSession | None:
        """Atomically rotate a session's refresh token and slide its expiry.

        The rotation is a compare-and-swap under the store's OS file lock: the caller
        must present the refresh token currently stored. A mismatch means the token was
        already rotated (concurrent refresh or replayed/stolen token); the session is
        revoked and OIDCSessionReuseError is raised. Expiry slides forward but never
        past the fixed absolute session lifetime measured from creation. Returns None
        if the session no longer exists or has expired.
        """
        if (not isinstance(expected_refresh_token, str) or not expected_refresh_token
                or len(expected_refresh_token) > 16384):
            raise OIDCSessionError("Expected OIDC refresh token is invalid")
        if (not isinstance(new_refresh_token, str) or not new_refresh_token
                or len(new_refresh_token) > 16384):
            raise OIDCSessionError("New OIDC refresh token is invalid")
        if type(extend_seconds) is not int or not 60 <= extend_seconds <= _MAX_SESSION_SECONDS:
            raise OIDCSessionError("OIDC session extension must be between 60 seconds and 12 hours")
        digest = self._digest(session_id)
        now = int(self._clock())
        with self._guard():
            doc = self._read()
            record = doc["sessions"].get(digest)
            if record is None:
                return None
            if record["expires_at"] <= now:
                doc["sessions"].pop(digest, None)
                self._write(doc)
                return None
            stored = record.get("refresh_token")
            if not isinstance(stored, str) or not hmac.compare_digest(stored, expected_refresh_token):
                # Reuse/replay of a rotated refresh token: fail closed by revoking.
                doc["sessions"].pop(digest, None)
                self._write(doc)
                raise OIDCSessionReuseError("OIDC refresh token reuse detected; session revoked")
            new_expiry = min(now + extend_seconds, record["created_at"] + _MAX_SESSION_SECONDS)
            if new_expiry <= now:
                doc["sessions"].pop(digest, None)
                self._write(doc)
                return None
            record["refresh_token"] = new_refresh_token
            record["expires_at"] = new_expiry
            doc["sessions"][digest] = record
            self._write(doc)
            return OIDCSession(**record)

    def revoke_session(self, session_id: str) -> bool:
        digest = self._digest(session_id)
        with self._guard():
            doc = self._read()
            existed = doc["sessions"].pop(digest, None) is not None
            if existed:
                self._write(doc)
            return existed

    def prune_expired(self) -> int:
        now = int(self._clock())
        with self._guard():
            doc = self._read()
            before = len(doc["sessions"])
            changed = self._prune(doc, now)
            if changed:
                self._write(doc)
            return before - len(doc["sessions"])

"""Validated, encrypted store of discovered / tracked job opportunities.

Part of the Career workspace, Phase 2 (job discovery + matching). This holds the
jobs surfaced by the discovery sources (Adzuna / Jooble APIs, email job-alerts —
built in a later increment) plus any job the user scores and saves by hand, each
with its match score against the Master Career Profile and a status the user
controls (new / interested / applied / rejected / archived).

Security posture (same spine as :mod:`agent.career_profile`):
  * AES-256-GCM at rest via ``storage.atomic_write_json(encrypt=True)`` and an
    OS file lock.
  * Bounded sizes everywhere; unknown top-level keys rejected; fails closed on
    malformed data.
  * Job text is *external* public posting content, so it is NOT secret-screened
    with ``redact_text`` (that is for user-authored profile fields) — it is only
    length-bounded and stripped of control characters.

This store never holds credentials, tokens or any apply/submit capability. It is
a local record only; nothing here contacts a job board.
"""
from __future__ import annotations

import copy
import hashlib
import math
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.storage import atomic_write_json, load_json
from agent.user_profile import _profile_file_lock  # reuse the audited OS lock

JOB_STORE_FILE = BASE_DIR / "history" / "jobs.json"

MAX_JOBS = 5000
MAX_TITLE = 300
MAX_COMPANY = 200
MAX_LOCATION = 200
MAX_URL = 1000
MAX_SOURCE = 80
MAX_EXTERNAL_ID = 200
MAX_DESCRIPTION = 20000
MAX_SALARY_TEXT = 120
MAX_NOTES = 4000
MAX_LIST_ITEMS = 60
MAX_SALARY = 100_000_000

STATUSES = ("new", "interested", "applied", "rejected", "archived")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class JobStoreError(RuntimeError):
    """Job store data is invalid or unavailable."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, field: str, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    value = _CONTROL_RE.sub("", value).strip()
    return value[:max_len]


def _opt_number(value: Any, field: str, *, upper: float = MAX_SALARY) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number or null")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > upper:
        raise ValueError(f"{field} must be between 0 and {upper}")
    return number


def _str_list(value: Any, field: str, *, max_items: int = MAX_LIST_ITEMS,
              max_len: int = 160) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise ValueError(f"{field} must be a list of at most {max_items} items")
    out: List[str] = []
    for raw in value:
        item = _text(raw, field, max_len)
        if item:
            out.append(item)
    return out


def compute_job_id(source: str, external_id: str = "", url: str = "",
                   title: str = "", company: str = "") -> str:
    """Stable dedup id for a job.

    Prefer the source's own id, then the canonical URL, then a title+company
    fingerprint. Normalized so the same posting from the same source collapses.
    """
    src = (source or "").strip().lower()
    if external_id and external_id.strip():
        basis = f"{src}|id|{external_id.strip().lower()}"
    elif url and url.strip():
        u = url.strip().lower().split("?", 1)[0].rstrip("/")
        basis = f"{src}|url|{u}"
    else:
        basis = f"{src}|tc|{(title or '').strip().lower()}|{(company or '').strip().lower()}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


def normalize_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize one job record into the stored shape.

    ``score`` / ``matched_skills`` / ``missing_skills`` / ``fit_reasons`` are
    optional (filled by the matcher). ``status`` defaults to ``new``.
    """
    if not isinstance(job, dict):
        raise ValueError("job must be an object")

    source = _text(job.get("source"), "source", MAX_SOURCE) or "manual"
    external_id = _text(job.get("external_id"), "external_id", MAX_EXTERNAL_ID)
    url = _text(job.get("url"), "url", MAX_URL)
    title = _text(job.get("title"), "title", MAX_TITLE)
    company = _text(job.get("company"), "company", MAX_COMPANY)
    if not title and not company and not url:
        raise ValueError("job needs at least a title, company or url")

    status = job.get("status", "new")
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")

    score = job.get("score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)) \
                or not 0 <= float(score) <= 100:
            raise ValueError("score must be a number between 0 and 100 or null")
        score = round(float(score), 1)

    job_id = _text(job.get("id"), "id", 64) or compute_job_id(
        source, external_id, url, title, company
    )

    return {
        "id": job_id,
        "source": source,
        "external_id": external_id,
        "title": title,
        "company": company,
        "location": _text(job.get("location"), "location", MAX_LOCATION),
        "url": url,
        "description": _text(job.get("description"), "description", MAX_DESCRIPTION),
        "salary_text": _text(job.get("salary_text"), "salary_text", MAX_SALARY_TEXT),
        "salary_min": _opt_number(job.get("salary_min"), "salary_min"),
        "salary_max": _opt_number(job.get("salary_max"), "salary_max"),
        "currency": _text(job.get("currency"), "currency", 3).upper(),
        "posted": _text(job.get("posted"), "posted", 40),
        "discovered_at": _text(job.get("discovered_at"), "discovered_at", 40) or _utc_now(),
        "score": score,
        "matched_skills": _str_list(job.get("matched_skills"), "matched_skills"),
        "missing_skills": _str_list(job.get("missing_skills"), "missing_skills"),
        "fit_reasons": _str_list(job.get("fit_reasons"), "fit_reasons", max_len=300),
        "status": status,
        "notes": _text(job.get("notes"), "notes", MAX_NOTES),
    }


class JobStore:
    """Thread/process-safe encrypted store for discovered / tracked jobs."""

    def __init__(self, path: Optional[Path | str] = None):
        self.path = Path(path or JOB_STORE_FILE)
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise DataProtectionError("Job store path must not be a symbolic link")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._guard():
            self._read_unlocked()

    @contextmanager
    def _guard(self):
        with self._lock:
            with _profile_file_lock(self.path):
                yield

    def _default(self) -> Dict[str, Any]:
        return {"version": 1, "jobs": [], "updated_at": ""}

    def _read_unlocked(self) -> Dict[str, Any]:
        raw = load_json(self.path, default=self._default(), encrypt=True)
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise JobStoreError("Unsupported or malformed job store document")
        unknown = set(raw) - {"version", "jobs", "updated_at"}
        if unknown:
            raise JobStoreError(f"Unknown job store keys: {', '.join(sorted(unknown))}")
        jobs = raw.get("jobs") or []
        if not isinstance(jobs, list) or len(jobs) > MAX_JOBS:
            raise JobStoreError("job store 'jobs' is malformed or too large")
        try:
            normalized = [normalize_job(j) for j in jobs]
        except (TypeError, ValueError) as error:
            raise JobStoreError(f"Job store validation failed: {error}") from error
        return {"version": 1, "jobs": normalized, "updated_at": raw.get("updated_at", "")}

    def _write_unlocked(self, doc: Dict[str, Any]) -> None:
        jobs = doc.get("jobs") or []
        if len(jobs) > MAX_JOBS:
            raise JobStoreError(f"Refusing to store more than {MAX_JOBS} jobs")
        payload = {
            "version": 1,
            "jobs": [normalize_job(j) for j in jobs],
            "updated_at": _utc_now(),
        }
        atomic_write_json(self.path, payload, indent=2, ensure_ascii=False, encrypt=True)

    # ---- public API -----------------------------------------------------

    def add_or_update(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Insert a job, or update an existing one (matched by id).

        On update, user-owned fields (``status`` and ``notes``) are preserved
        unless the incoming job explicitly carries a non-default value — so a
        re-discovery never silently resets an ``applied`` job back to ``new``.
        """
        candidate = normalize_job(job)
        with self._guard():
            doc = self._read_unlocked()
            jobs = doc["jobs"]
            for i, existing in enumerate(jobs):
                if existing["id"] == candidate["id"]:
                    merged = dict(candidate)
                    # Preserve user-controlled state across re-discovery.
                    if not job.get("status"):
                        merged["status"] = existing["status"]
                    if not job.get("notes"):
                        merged["notes"] = existing["notes"]
                    merged["discovered_at"] = existing["discovered_at"]
                    jobs[i] = merged
                    self._write_unlocked(doc)
                    return copy.deepcopy(merged)
            if len(jobs) >= MAX_JOBS:
                raise JobStoreError(f"Job store is full ({MAX_JOBS}); archive or remove jobs first")
            jobs.append(candidate)
            self._write_unlocked(doc)
            return copy.deepcopy(candidate)

    def bulk_add(self, jobs: List[Dict[str, Any]]) -> Dict[str, int]:
        """Add/update many jobs; returns counts of added vs updated."""
        added = updated = 0
        with self._guard():
            doc = self._read_unlocked()
            index = {j["id"]: i for i, j in enumerate(doc["jobs"])}
            for raw in jobs:
                candidate = normalize_job(raw)
                if candidate["id"] in index:
                    existing = doc["jobs"][index[candidate["id"]]]
                    merged = dict(candidate)
                    if not raw.get("status"):
                        merged["status"] = existing["status"]
                    if not raw.get("notes"):
                        merged["notes"] = existing["notes"]
                    merged["discovered_at"] = existing["discovered_at"]
                    doc["jobs"][index[candidate["id"]]] = merged
                    updated += 1
                else:
                    if len(doc["jobs"]) >= MAX_JOBS:
                        break
                    doc["jobs"].append(candidate)
                    index[candidate["id"]] = len(doc["jobs"]) - 1
                    added += 1
            self._write_unlocked(doc)
        return {"added": added, "updated": updated}

    def list_jobs(self, *, status: Optional[str] = None, min_score: Optional[float] = None,
                  limit: int = 50) -> List[Dict[str, Any]]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        with self._guard():
            jobs = [copy.deepcopy(j) for j in self._read_unlocked()["jobs"]]
        if status is not None:
            jobs = [j for j in jobs if j["status"] == status]
        if min_score is not None:
            jobs = [j for j in jobs if (j["score"] or 0) >= min_score]
        jobs.sort(key=lambda j: (j["score"] if j["score"] is not None else -1), reverse=True)
        limit = max(1, min(int(limit), MAX_JOBS))
        return jobs[:limit]

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._guard():
            for j in self._read_unlocked()["jobs"]:
                if j["id"] == job_id:
                    return copy.deepcopy(j)
        return None

    def set_status(self, job_id: str, status: str, notes: Optional[str] = None) -> Dict[str, Any]:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        with self._guard():
            doc = self._read_unlocked()
            for j in doc["jobs"]:
                if j["id"] == job_id:
                    j["status"] = status
                    if notes is not None:
                        j["notes"] = _text(notes, "notes", MAX_NOTES)
                    self._write_unlocked(doc)
                    return copy.deepcopy(j)
        raise JobStoreError(f"No job with id {job_id}")

    def remove(self, job_id: str) -> bool:
        with self._guard():
            doc = self._read_unlocked()
            before = len(doc["jobs"])
            doc["jobs"] = [j for j in doc["jobs"] if j["id"] != job_id]
            if len(doc["jobs"]) == before:
                return False
            self._write_unlocked(doc)
            return True

    def counts(self) -> Dict[str, int]:
        with self._guard():
            jobs = self._read_unlocked()["jobs"]
        out = {"total": len(jobs)}
        for s in STATUSES:
            out[s] = sum(1 for j in jobs if j["status"] == s)
        return out

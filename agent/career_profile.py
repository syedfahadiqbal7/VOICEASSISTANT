"""Validated, encrypted Master Career Profile storage.

This is the single source of verified career truth used across the Career
workspace (CV audit/generation, GitHub analysis, job matching, applications and
interview prep). It is deliberately separate from ``agent/user_profile.py``,
which holds only lightweight recommendation preferences.

Security posture (same spine as the rest of ``history/``):
  * AES-256-GCM at rest via ``storage.atomic_write_json(encrypt=True)`` and an
    OS file lock, exactly like :mod:`agent.user_profile`.
  * Every free-text value runs through :func:`agent.redaction.redact_text`; if
    redaction would change it, the value is rejected. This blocks API keys,
    tokens, private keys and long government-ID / card-like numbers (e.g. a
    passport or Emirates ID) from ever being stored.
  * Bounded sizes everywhere; unknown keys rejected; fails closed on bad data.

This store NEVER holds passwords, OAuth tokens, passport/ID numbers, card or
bank details. ``visa_status`` / ``work_authorization`` are short free-text
*status* descriptions only (e.g. "UAE residence visa", "needs EU sponsorship").
"""
from __future__ import annotations

import copy
import math
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.redaction import redact_text
from agent.storage import atomic_write_json, load_json
from agent.user_profile import _profile_file_lock  # reuse the audited OS lock

CAREER_PROFILE_FILE = BASE_DIR / "history" / "career_profile.json"

MAX_LIST_ITEMS = 60
MAX_EXPERIENCE = 40
MAX_PROJECTS = 60
MAX_EDUCATION = 20
MAX_BULLETS = 30
MAX_SUMMARY = 2500
MAX_SALARY = 100_000_000  # guards against absurd / mistyped values
MAX_SALARY_REGIONS = 10
MAX_TARGET_DAYS = 3650

_WORK_MODE = {"any", "remote_only", "hybrid", "on_site"}
_SALARY_PERIOD = {"year", "month", "day", "hour"}
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_URL = re.compile(r"^https?://", re.IGNORECASE)


class CareerProfileError(RuntimeError):
    """Career profile data is invalid, unavailable or unsafe to update."""


DEFAULT_PROFILE: Dict[str, Any] = {
    "version": 1,
    "personal": {
        "full_name": "",
        "headline": "",
        "location": "",
        "linkedin_url": "",
        "github_url": "",
        "website_url": "",
    },
    "summary": "",
    "current": {
        "title": "",
        "employer": "",
        "responsibilities": [],
    },
    "years_experience": None,
    "skills": {
        "technical": [],
        "architecture": [],
        "leadership": [],
        "tools": [],
    },
    "experience": [],
    "projects": [],
    "certifications": [],
    "education": [],
    "preferences": {
        "preferred_countries": [],
        "preferred_locations": [],
        "employment_types": [],
        "work_mode": "any",
        "expected_salary": {
            "min": None,
            "max": None,
            "currency": "",
            "period": "year",
        },
        "salary_expectations": [],
        "target_job_days": None,
        "visa_status": "",
        "work_authorization": [],
        "willing_to_relocate": False,
        "notice_period": "",
    },
    "updated_at": "",
}

_TOP_LEVEL = set(DEFAULT_PROFILE) - {"version", "updated_at"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_text(value: Any, field: str, max_length: int = 160) -> str:
    """Trim, bound and secret-screen a single free-text value."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    value = value.strip()
    if len(value) > max_length:
        raise ValueError(f"{field} exceeds {max_length} characters")
    if any(ord(ch) < 32 and ch not in "\t" for ch in value):
        raise ValueError(f"{field} contains unsupported control characters")
    if value and redact_text(value) != value:
        raise ValueError(
            f"{field} appears to contain a secret or ID number; remove it before saving"
        )
    return value


def _url(value: Any, field: str) -> str:
    text = _safe_text(value, field, 300)
    if text and not _URL.match(text):
        raise ValueError(f"{field} must start with http:// or https://")
    return text


def _string_list(value: Any, field: str, *, max_items: int = MAX_LIST_ITEMS,
                 max_len: int = 160) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise ValueError(f"{field} must be a list of at most {max_items} items")
    out: List[str] = []
    seen = set()
    for raw in value:
        item = _safe_text(raw, field, max_len)
        if not item:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _only_keys(value: Any, allowed: set[str], field: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"Unknown {field} fields: {', '.join(sorted(unknown))}")
    return value


def _opt_number(value: Any, field: str, *, upper: float) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number or null")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > upper:
        raise ValueError(f"{field} must be between 0 and {upper}")
    return number


def _history_entry(item: Any, field: str) -> Dict[str, Any]:
    item = _only_keys(
        item,
        {"title", "employer", "location", "start", "end", "highlights"},
        field,
    )
    title = _safe_text(item.get("title"), f"{field}.title", 160)
    if not title:
        raise ValueError(f"{field}.title cannot be empty")
    return {
        "title": title,
        "employer": _safe_text(item.get("employer"), f"{field}.employer", 160),
        "location": _safe_text(item.get("location"), f"{field}.location", 120),
        "start": _safe_text(item.get("start"), f"{field}.start", 40),
        "end": _safe_text(item.get("end"), f"{field}.end", 40),
        "highlights": _string_list(
            item.get("highlights"), f"{field}.highlights",
            max_items=MAX_BULLETS, max_len=400,
        ),
    }


def _project_entry(item: Any, field: str) -> Dict[str, Any]:
    item = _only_keys(item, {"name", "url", "description", "tech"}, field)
    name = _safe_text(item.get("name"), f"{field}.name", 160)
    if not name:
        raise ValueError(f"{field}.name cannot be empty")
    return {
        "name": name,
        "url": _url(item.get("url"), f"{field}.url"),
        "description": _safe_text(item.get("description"), f"{field}.description", 600),
        "tech": _string_list(item.get("tech"), f"{field}.tech", max_items=40),
    }


def _salary_entry(item: Any, field: str) -> Dict[str, Any]:
    item = _only_keys(item, {"region", "min", "max", "currency", "period"}, field)
    region = _safe_text(item.get("region"), f"{field}.region", 80)
    if not region:
        raise ValueError(f"{field}.region cannot be empty")
    period = item.get("period", "year")
    if not isinstance(period, str) or period not in _SALARY_PERIOD:
        raise ValueError(f"{field}.period is invalid")
    currency = _safe_text(item.get("currency", ""), f"{field}.currency", 3).upper()
    if currency and not _CURRENCY.fullmatch(currency):
        raise ValueError(f"{field}.currency must be a three-letter code")
    smin = _opt_number(item.get("min"), f"{field}.min", upper=MAX_SALARY)
    smax = _opt_number(item.get("max"), f"{field}.max", upper=MAX_SALARY)
    if smin is not None and smax is not None and smin > smax:
        raise ValueError(f"{field}.min cannot exceed {field}.max")
    return {"region": region, "min": smin, "max": smax, "currency": currency, "period": period}


def _education_entry(item: Any, field: str) -> Dict[str, Any]:
    item = _only_keys(item, {"degree", "institution", "year"}, field)
    degree = _safe_text(item.get("degree"), f"{field}.degree", 200)
    if not degree:
        raise ValueError(f"{field}.degree cannot be empty")
    return {
        "degree": degree,
        "institution": _safe_text(item.get("institution"), f"{field}.institution", 200),
        "year": _safe_text(item.get("year"), f"{field}.year", 20),
    }


class CareerProfileStore:
    """Thread/process-safe encrypted store for the Master Career Profile."""

    def __init__(self, path: Optional[Path | str] = None):
        self.path = Path(path or CAREER_PROFILE_FILE)
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise DataProtectionError("Career profile path must not be a symbolic link")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._guard():
            self._read_unlocked()

    @contextmanager
    def _guard(self):
        with self._lock:
            with _profile_file_lock(self.path):
                yield

    def _read_unlocked(self) -> Dict[str, Any]:
        raw = load_json(self.path, default=copy.deepcopy(DEFAULT_PROFILE), encrypt=True)
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise CareerProfileError("Unsupported or malformed career profile document")
        unknown = set(raw) - set(DEFAULT_PROFILE)
        if unknown:
            raise CareerProfileError(
                f"Unknown career profile sections: {', '.join(sorted(unknown))}"
            )
        merged = copy.deepcopy(DEFAULT_PROFILE)
        for key, value in raw.items():
            if key == "version":
                continue
            if isinstance(merged.get(key), dict) and isinstance(value, dict):
                merged[key].update(value)
            else:
                merged[key] = value
        try:
            return self._validate(merged)
        except (TypeError, ValueError) as error:
            raise CareerProfileError(f"Career profile validation failed: {error}") from error

    def _write_unlocked(self, profile: Dict[str, Any]) -> None:
        atomic_write_json(self.path, self._validate(profile), indent=2,
                          ensure_ascii=False, encrypt=True)

    @staticmethod
    def _validate(profile: Dict[str, Any]) -> Dict[str, Any]:
        data = copy.deepcopy(profile)
        if data.get("version") != 1:
            raise ValueError("profile version must be 1")

        personal = _only_keys(data.get("personal"), set(DEFAULT_PROFILE["personal"]), "personal")
        data["personal"] = {
            "full_name": _safe_text(personal.get("full_name"), "personal.full_name", 120),
            "headline": _safe_text(personal.get("headline"), "personal.headline", 220),
            "location": _safe_text(personal.get("location"), "personal.location", 120),
            "linkedin_url": _url(personal.get("linkedin_url"), "personal.linkedin_url"),
            "github_url": _url(personal.get("github_url"), "personal.github_url"),
            "website_url": _url(personal.get("website_url"), "personal.website_url"),
        }

        data["summary"] = _safe_text(data.get("summary"), "summary", MAX_SUMMARY)

        current = _only_keys(data.get("current"), set(DEFAULT_PROFILE["current"]), "current")
        data["current"] = {
            "title": _safe_text(current.get("title"), "current.title", 160),
            "employer": _safe_text(current.get("employer"), "current.employer", 160),
            "responsibilities": _string_list(
                current.get("responsibilities"), "current.responsibilities",
                max_items=MAX_BULLETS, max_len=400,
            ),
        }

        data["years_experience"] = _opt_number(
            data.get("years_experience"), "years_experience", upper=80
        )

        skills = _only_keys(data.get("skills"), set(DEFAULT_PROFILE["skills"]), "skills")
        data["skills"] = {
            key: _string_list(skills.get(key), f"skills.{key}")
            for key in DEFAULT_PROFILE["skills"]
        }

        raw_experience = data.get("experience") or []
        if not isinstance(raw_experience, list) or len(raw_experience) > MAX_EXPERIENCE:
            raise ValueError(f"experience must be a list of at most {MAX_EXPERIENCE} entries")
        data["experience"] = [_history_entry(item, "experience") for item in raw_experience]

        raw_projects = data.get("projects") or []
        if not isinstance(raw_projects, list) or len(raw_projects) > MAX_PROJECTS:
            raise ValueError(f"projects must be a list of at most {MAX_PROJECTS} entries")
        data["projects"] = [_project_entry(item, "projects") for item in raw_projects]

        data["certifications"] = _string_list(
            data.get("certifications"), "certifications", max_len=200
        )

        raw_education = data.get("education") or []
        if not isinstance(raw_education, list) or len(raw_education) > MAX_EDUCATION:
            raise ValueError(f"education must be a list of at most {MAX_EDUCATION} entries")
        data["education"] = [_education_entry(item, "education") for item in raw_education]

        prefs = _only_keys(data.get("preferences"), set(DEFAULT_PROFILE["preferences"]), "preferences")
        work_mode = prefs.get("work_mode", "any")
        if not isinstance(work_mode, str) or work_mode not in _WORK_MODE:
            raise ValueError("preferences.work_mode is invalid")
        willing = prefs.get("willing_to_relocate", False)
        if not isinstance(willing, bool):
            raise ValueError("preferences.willing_to_relocate must be boolean")

        salary = _only_keys(
            prefs.get("expected_salary") or {},
            set(DEFAULT_PROFILE["preferences"]["expected_salary"]),
            "preferences.expected_salary",
        )
        period = salary.get("period", "year")
        if not isinstance(period, str) or period not in _SALARY_PERIOD:
            raise ValueError("expected_salary.period is invalid")
        currency = _safe_text(salary.get("currency", ""), "expected_salary.currency", 3).upper()
        if currency and not _CURRENCY.fullmatch(currency):
            raise ValueError("expected_salary.currency must be a three-letter code")
        salary_min = _opt_number(salary.get("min"), "expected_salary.min", upper=MAX_SALARY)
        salary_max = _opt_number(salary.get("max"), "expected_salary.max", upper=MAX_SALARY)
        if salary_min is not None and salary_max is not None and salary_min > salary_max:
            raise ValueError("expected_salary.min cannot exceed expected_salary.max")

        raw_sal_exp = prefs.get("salary_expectations") or []
        if not isinstance(raw_sal_exp, list) or len(raw_sal_exp) > MAX_SALARY_REGIONS:
            raise ValueError(
                f"preferences.salary_expectations must be a list of at most {MAX_SALARY_REGIONS} entries"
            )
        salary_expectations = [_salary_entry(i, "salary_expectations") for i in raw_sal_exp]

        target_days = prefs.get("target_job_days")
        if target_days in (None, ""):
            target_days = None
        elif (isinstance(target_days, bool) or not isinstance(target_days, int)
              or not 1 <= target_days <= MAX_TARGET_DAYS):
            raise ValueError(
                f"preferences.target_job_days must be an integer from 1 to {MAX_TARGET_DAYS}"
            )

        data["preferences"] = {
            "preferred_countries": _string_list(
                prefs.get("preferred_countries"), "preferences.preferred_countries"
            ),
            "preferred_locations": _string_list(
                prefs.get("preferred_locations"), "preferences.preferred_locations"
            ),
            "employment_types": _string_list(
                prefs.get("employment_types"), "preferences.employment_types"
            ),
            "work_mode": work_mode,
            "expected_salary": {
                "min": salary_min,
                "max": salary_max,
                "currency": currency,
                "period": period,
            },
            "salary_expectations": salary_expectations,
            "target_job_days": target_days,
            "visa_status": _safe_text(prefs.get("visa_status"), "preferences.visa_status", 220),
            "work_authorization": _string_list(
                prefs.get("work_authorization"), "preferences.work_authorization", max_len=120
            ),
            "willing_to_relocate": willing,
            "notice_period": _safe_text(prefs.get("notice_period"), "preferences.notice_period", 60),
        }

        data["updated_at"] = _safe_text(data.get("updated_at"), "updated_at", 40)
        return data

    # ---- public API -----------------------------------------------------

    def get_profile(self) -> Dict[str, Any]:
        with self._guard():
            return copy.deepcopy(self._read_unlocked())

    def update_profile(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Shallow-merge top-level sections, then validate and persist."""
        if not isinstance(updates, dict):
            raise ValueError("profile updates must be an object")
        unknown = set(updates) - _TOP_LEVEL
        if unknown:
            raise ValueError(f"Unknown profile sections: {', '.join(sorted(unknown))}")
        with self._guard():
            current = self._read_unlocked()
            candidate = copy.deepcopy(current)
            for key, value in updates.items():
                if isinstance(candidate.get(key), dict) and isinstance(value, dict):
                    candidate[key].update(value)
                else:
                    candidate[key] = value
            candidate["updated_at"] = _utc_now()
            candidate = self._validate(candidate)
            self._write_unlocked(candidate)
            return copy.deepcopy(candidate)

    def replace_profile(self, profile: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the whole document (used for a full re-import)."""
        if not isinstance(profile, dict):
            raise ValueError("profile must be an object")
        candidate = copy.deepcopy(DEFAULT_PROFILE)
        for key, value in profile.items():
            if key not in DEFAULT_PROFILE:
                raise ValueError(f"Unknown profile section: {key}")
            if isinstance(candidate.get(key), dict) and isinstance(value, dict):
                candidate[key].update(value)
            else:
                candidate[key] = value
        candidate["version"] = 1
        candidate["updated_at"] = _utc_now()
        with self._guard():
            candidate = self._validate(candidate)
            self._write_unlocked(candidate)
            return copy.deepcopy(candidate)

    def completeness(self) -> Dict[str, Any]:
        """Report which key fields are populated, to guide what to ask the user.

        Never invents data; only measures what is present.
        """
        profile = self.get_profile()
        checks = {
            "full_name": bool(profile["personal"]["full_name"]),
            "headline": bool(profile["personal"]["headline"]),
            "summary": bool(profile["summary"]),
            "current_title": bool(profile["current"]["title"]),
            "years_experience": profile["years_experience"] is not None,
            "technical_skills": bool(profile["skills"]["technical"]),
            "experience": bool(profile["experience"]),
            "projects": bool(profile["projects"]),
            "certifications": bool(profile["certifications"]),
            "education": bool(profile["education"]),
            "preferred_locations": bool(profile["preferences"]["preferred_locations"]),
            "work_authorization": bool(profile["preferences"]["work_authorization"]),
        }
        present = [k for k, ok in checks.items() if ok]
        missing = [k for k, ok in checks.items() if not ok]
        pct = round(100 * len(present) / max(1, len(checks)))
        return {
            "fields": checks,
            "present": present,
            "missing": missing,
            "percent_complete": pct,
        }

    def target_roles(self) -> List[str]:
        """Best-effort target roles for matching/ATS (headline + current title)."""
        profile = self.get_profile()
        roles: List[str] = []
        for value in (profile["personal"]["headline"], profile["current"]["title"]):
            value = value.strip()
            if value and value.casefold() not in {r.casefold() for r in roles}:
                roles.append(value)
        return roles

    def context_snippet(self, max_chars: int = 900) -> str:
        """Compact, human-readable profile summary for grounding other tools."""
        profile = self.get_profile()
        lines: List[str] = []
        personal = profile["personal"]
        if personal["full_name"] or personal["headline"]:
            lines.append(" — ".join(x for x in (personal["full_name"], personal["headline"]) if x))
        if profile["years_experience"] is not None:
            lines.append(f"Experience: ~{profile['years_experience']:g} years")
        if profile["current"]["title"]:
            cur = profile["current"]["title"]
            if profile["current"]["employer"]:
                cur += f" @ {profile['current']['employer']}"
            lines.append("Current: " + cur)
        if profile["skills"]["technical"]:
            lines.append("Technical: " + ", ".join(profile["skills"]["technical"][:12]))
        if profile["skills"]["architecture"]:
            lines.append("Architecture: " + ", ".join(profile["skills"]["architecture"][:8]))
        prefs = profile["preferences"]
        if prefs["preferred_locations"]:
            lines.append("Preferred locations: " + ", ".join(prefs["preferred_locations"][:8]))
        if prefs["work_authorization"]:
            lines.append("Work authorization: " + ", ".join(prefs["work_authorization"][:6]))
        return "\n".join(lines)[: max(0, min(int(max_chars), 3000))]

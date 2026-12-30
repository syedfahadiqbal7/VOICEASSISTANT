"""Sync discovered / tracked jobs into the ForJob Excel tracker (Career Phase 2).

Writes jobs from the encrypted job store into the **Job Applications** sheet of
the ForJob tracker workbook (created by the ``forjob_tracker`` plugin). Runs
host-side because it reads the encrypted ``history/`` job store.

Safety / behaviour:
  * **Append-only, never clobber.** It only adds rows for jobs not already in the
    sheet (matched by Job ID or Original Job URL). Rows you have edited by hand —
    status, notes, interview stages — are never touched.
  * The workbook's live Dashboard formulas, data-validation dropdowns and charts
    are preserved (openpyxl round-trips them in this project's version; a test
    asserts it).
  * It refuses if the tracker does not exist yet, pointing you at
    ``forjob_create_tracker`` — it does not silently create a chart-less copy.
  * Writing a file is a mutating action, so the call passes through the security
    gate. Output stays under your home folder.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from tools.base import BaseTool

SHEET_NAME = "Job Applications"

# job-store status -> tracker Status (a value from the sheet's dropdown list).
_STATUS_MAP = {
    "new": "Discovered",
    "interested": "Shortlisted",
    "applied": "Applied",
    "rejected": "Rejected",
    "archived": "Withdrawn",
}

_EUROPE = ("uk", "united kingdom", "england", "london", "germany", "berlin",
           "netherlands", "amsterdam", "ireland", "dublin", "france", "paris",
           "spain", "madrid", "portugal", "lisbon", "sweden", "poland", "europe")
_UAE = ("uae", "u.a.e", "dubai", "abu dhabi", "sharjah", "united arab emirates")
_PAKISTAN = ("pakistan", "karachi", "lahore", "islamabad", "rawalpindi")


def _country_bucket(location: str, description: str = "") -> str:
    low = f"{location} {description}".lower()
    if any(k in low for k in _UAE):
        return "UAE"
    if any(k in low for k in _PAKISTAN):
        return "Pakistan"
    if any(k in low for k in _EUROPE):
        return "Europe"
    if "remote" in low:
        return "Remote"
    return "Other" if location.strip() else ""


def _work_mode(location: str, description: str) -> str:
    low = f"{location} {description}".lower()
    if "remote" in low or "work from home" in low:
        return "Remote"
    if "hybrid" in low:
        return "Hybrid"
    if "on-site" in low or "on site" in low or "onsite" in low:
        return "On-site"
    return ""


def _canon(url: str) -> str:
    return (url or "").strip().split("?", 1)[0].rstrip("/").lower()


def _salary_text(job: Dict[str, Any]) -> str:
    if job.get("salary_text"):
        return str(job["salary_text"])
    lo, hi = job.get("salary_min"), job.get("salary_max")
    if lo or hi:
        return "-".join(f"{v:,.0f}" for v in (lo, hi) if v)
    return ""


class JobTrackerSyncTool(BaseTool):
    def __init__(self, job_store_factory: Optional[Callable[[], Any]] = None):
        self._job_factory = job_store_factory
        self._job_store = None

    def _jobs(self):
        if self._job_store is None:
            if self._job_factory is not None:
                self._job_store = self._job_factory()
            else:
                from agent.job_store import JobStore
                self._job_store = JobStore()
        return self._job_store

    @property
    def name(self) -> str:
        return "job_tracker_sync"

    @property
    def description(self) -> str:
        return (
            "Write discovered / tracked jobs from the local job store into the "
            "Job Applications sheet of the ForJob Excel tracker "
            "(Desktop/ForJob/Tracker/). Append-only: it never overwrites rows you "
            "edited by hand, and it keeps the workbook's live formulas, dropdowns "
            "and charts. Does not create the tracker (run forjob_create_tracker "
            "first) and never applies to a job. Use when the user asks to sync, "
            "export or add discovered jobs to the Excel tracker."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "status": {"type": "string",
                           "description": "Only sync jobs with this store status "
                                          "(new|interested|applied|rejected|archived). Default: all but archived."},
                "min_score": {"type": "number", "description": "Only sync jobs scoring at least this."},
                "path": {"type": "string", "description": "Tracker .xlsx path. Default Desktop/ForJob/Tracker/ForJob_Master_Job_Tracker.xlsx."},
            },
            "required": [],
        }

    @staticmethod
    def _resolve_path(path: str) -> Path:
        home = Path(os.path.expanduser("~")).resolve()
        if path and path.strip():
            cand = Path(path.strip().strip('"').strip("'")).expanduser()
            resolved = (cand if cand.is_absolute() else home / cand).resolve()
            try:
                resolved.relative_to(home)
            except ValueError:
                raise ValueError(f"Tracker path must be inside your home folder ({home}).")
            return resolved
        return home / "Desktop" / "ForJob" / "Tracker" / "ForJob_Master_Job_Tracker.xlsx"

    def execute(self, status: str = "", min_score: Any = None, path: str = "",
                **_ignored) -> Dict[str, Any]:
        try:
            from openpyxl import load_workbook
        except ImportError:
            return {"content": "openpyxl not installed (pip install openpyxl).", "is_error": True}

        status = (status or "").strip().lower() or None
        try:
            mscore = float(min_score) if min_score not in (None, "") else None
        except (TypeError, ValueError):
            mscore = None

        try:
            wb_path = self._resolve_path(path)
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}
        if not wb_path.is_file():
            return {
                "content": (
                    f"Tracker not found at {wb_path}. Create it first with "
                    "forjob_create_tracker, then sync."
                ),
                "is_error": True,
            }

        try:
            jobs = self._jobs().list_jobs(status=status, min_score=mscore, limit=5000)
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}
        except Exception as exc:
            return {"content": f"Could not read the job store: {exc}", "is_error": True}
        if status is None:
            jobs = [j for j in jobs if j["status"] != "archived"]
        if not jobs:
            return {"content": "No jobs to sync (job store is empty or filtered out).",
                    "is_error": False}

        try:
            wb = load_workbook(str(wb_path))
        except Exception as exc:
            return {"content": f"Could not open the tracker workbook: {exc}", "is_error": True}
        if SHEET_NAME not in wb.sheetnames:
            return {"content": f"The tracker has no '{SHEET_NAME}' sheet; is this the ForJob tracker?",
                    "is_error": True}
        ws = wb[SHEET_NAME]

        # Map headers by name so column order changes don't break the sync.
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
        col = {}
        for idx, name in enumerate(header_row, start=1):
            if name:
                col[str(name).strip()] = idx
        if "Job ID" not in col or "Job Title" not in col:
            return {"content": "The Job Applications sheet is missing expected headers.",
                    "is_error": True}

        # Existing keys, to append only what is new (never clobber manual edits).
        existing_ids: set = set()
        existing_urls: set = set()
        id_c = col.get("Job ID")
        url_c = col.get("Original Job URL")
        for row in ws.iter_rows(min_row=2, values_only=True):
            if id_c and id_c <= len(row) and row[id_c - 1]:
                existing_ids.add(str(row[id_c - 1]).strip())
            if url_c and url_c <= len(row) and row[url_c - 1]:
                existing_urls.add(_canon(str(row[url_c - 1])))

        added = 0
        skipped = 0
        for j in jobs:
            jid = j["id"]
            canon = _canon(j.get("url", ""))
            if jid in existing_ids or (canon and canon in existing_urls):
                skipped += 1
                continue
            values = self._row_values(j)
            row_idx = ws.max_row + 1
            for header, value in values.items():
                if header in col:
                    ws.cell(row=row_idx, column=col[header], value=value)
            existing_ids.add(jid)
            if canon:
                existing_urls.add(canon)
            added += 1

        if added == 0:
            return {"content": f"Tracker already up to date — all {skipped} job(s) were already present.",
                    "is_error": False}

        try:
            wb.save(str(wb_path))
        except PermissionError:
            return {"content": f"Could not save {wb_path.name} — close it in Excel and try again.",
                    "is_error": True}
        except Exception as exc:
            return {"content": f"Could not save the tracker: {exc}", "is_error": True}

        return {
            "content": (
                f"Synced to the ForJob tracker: added {added} new job(s), "
                f"skipped {skipped} already present.\n"
                f"File: {wb_path}\n"
                "Existing rows (your manual edits) were left untouched. "
                "Set 'Submission Verified? = Yes' yourself once you confirm each application."
            ),
            "is_error": False,
        }

    @staticmethod
    def _row_values(j: Dict[str, Any]) -> Dict[str, Any]:
        location = j.get("location", "") or ""
        description = j.get("description", "") or ""
        discovered = (j.get("discovered_at", "") or "")[:10]
        score = j.get("score")
        return {
            "Job ID": j["id"],
            "Company": j.get("company", ""),
            "Job Title": j.get("title", ""),
            "Country": _country_bucket(location, description),
            "City / Location": location,
            "Job Description": description[:500],
            "Original Job URL": j.get("url", ""),
            "Match Score (%)": score if isinstance(score, (int, float)) else "",
            "Salary / Range": _salary_text(j),
            "Currency": j.get("currency", ""),
            "Work Mode": _work_mode(location, description),
            "Application Type": "External",
            "Date Discovered": discovered,
            "Status": _STATUS_MAP.get(j.get("status", "new"), "Discovered"),
            "Submission Verified?": "No",
            "Next Action": "Review fit and decide whether to apply",
            "Notes": "; ".join((j.get("fit_reasons") or [])[:2]) or "Imported from assistant job tracker",
        }

"""Tests for job_tracker_sync: write discovered jobs into the real ForJob
tracker workbook while preserving its charts, dropdowns and formulas, appending
only new rows, and never clobbering manual edits.

Uses the actual forjob_tracker plugin to build a real tracker, so the test
exercises the true workbook structure.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("openpyxl")
from openpyxl import load_workbook  # noqa: E402

from agent.job_store import JobStore  # noqa: E402
from agent.tool_registry import ToolRegistry  # noqa: E402
from tools.job_tracker_sync import JobTrackerSyncTool, _country_bucket, _STATUS_MAP  # noqa: E402
from plugins.forjob_tracker import ForJobCreateTrackerTool  # noqa: E402


def _make_tracker(tmp_path) -> Path:
    out = tmp_path / "ForJob_Master_Job_Tracker.xlsx"
    res = ForJobCreateTrackerTool().execute(path=str(out))
    assert res["is_error"] is False, res["content"]
    assert out.is_file()
    return out


def _store_with_jobs(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.bulk_add([
        {"source": "adzuna", "url": "https://x/1", "title": "Solution Architect",
         "company": "Acme", "location": "Dubai, UAE", "score": 88,
         "description": "C# Azure microservices", "status": "new",
         "fit_reasons": ["Strong skill overlap"]},
        {"source": "jooble", "url": "https://x/2", "title": "Cloud Architect",
         "company": "Beta", "location": "Remote", "score": 71,
         "description": "AWS Kubernetes", "status": "interested"},
    ])
    return store


def _charts(path: Path):
    wb = load_workbook(str(path))
    return len(getattr(wb["Dashboard"], "_charts", []))


def test_registered():
    assert ToolRegistry().get("job_tracker_sync") is not None


def test_sync_appends_and_preserves_workbook(tmp_path):
    tracker = _make_tracker(tmp_path)
    charts_before = _charts(tracker)
    assert charts_before >= 2  # status + country charts exist

    store = _store_with_jobs(tmp_path)
    tool = JobTrackerSyncTool(lambda: store)
    res = tool.execute(path=str(tracker))
    assert res["is_error"] is False, res["content"]
    assert "added 2" in res["content"]

    wb = load_workbook(str(tracker))
    ws = wb["Job Applications"]
    header = [c.value for c in ws[1]]
    id_col = header.index("Job ID") + 1
    title_col = header.index("Job Title") + 1
    status_col = header.index("Status") + 1

    rows = {ws.cell(row=r, column=id_col).value: r for r in range(2, ws.max_row + 1)
            if ws.cell(row=r, column=id_col).value}
    saved_ids = {j["id"] for j in store.list_jobs()}
    assert saved_ids.issubset(set(rows)), "both jobs should be present by Job ID"

    # Mapped status + data landed.
    titles = [ws.cell(row=r, column=title_col).value for r in range(2, ws.max_row + 1)]
    assert "Solution Architect" in titles
    statuses = [ws.cell(row=r, column=status_col).value for r in range(2, ws.max_row + 1)]
    assert "Discovered" in statuses and "Shortlisted" in statuses

    # Charts and data validations survived the round-trip.
    assert _charts(tracker) == charts_before
    assert len(ws.data_validations.dataValidation) >= 1


def test_resync_is_idempotent(tmp_path):
    tracker = _make_tracker(tmp_path)
    store = _store_with_jobs(tmp_path)
    tool = JobTrackerSyncTool(lambda: store)
    tool.execute(path=str(tracker))
    rows_after_first = load_workbook(str(tracker))["Job Applications"].max_row

    res = tool.execute(path=str(tracker))
    assert res["is_error"] is False
    assert "added 0" in res["content"] or "already up to date" in res["content"].lower()
    assert load_workbook(str(tracker))["Job Applications"].max_row == rows_after_first


def test_resync_does_not_clobber_manual_edits(tmp_path):
    tracker = _make_tracker(tmp_path)
    store = _store_with_jobs(tmp_path)
    tool = JobTrackerSyncTool(lambda: store)
    tool.execute(path=str(tracker))

    # User manually advances a synced row's status in Excel.
    wb = load_workbook(str(tracker))
    ws = wb["Job Applications"]
    header = [c.value for c in ws[1]]
    id_col = header.index("Job ID") + 1
    status_col = header.index("Status") + 1
    target_id = store.list_jobs()[0]["id"]
    edited_row = next(r for r in range(2, ws.max_row + 1)
                      if ws.cell(row=r, column=id_col).value == target_id)
    ws.cell(row=edited_row, column=status_col, value="Interview Scheduled")
    wb.save(str(tracker))

    # Re-sync must not reset it.
    tool.execute(path=str(tracker))
    wb2 = load_workbook(str(tracker))["Job Applications"]
    assert wb2.cell(row=edited_row, column=status_col).value == "Interview Scheduled"


def test_missing_tracker_errors(tmp_path):
    store = _store_with_jobs(tmp_path)
    tool = JobTrackerSyncTool(lambda: store)
    res = tool.execute(path=str(tmp_path / "nope.xlsx"))
    assert res["is_error"] is True
    assert "forjob_create_tracker" in res["content"]


def test_path_outside_home_rejected(tmp_path):
    store = _store_with_jobs(tmp_path)
    tool = JobTrackerSyncTool(lambda: store)
    home = Path(os.path.expanduser("~")).resolve()
    outside = Path(home.anchor) / "tracker_escape_xyz.xlsx"
    res = tool.execute(path=str(outside))
    assert res["is_error"] is True
    assert "home folder" in res["content"].lower()


def test_country_bucket():
    assert _country_bucket("Dubai, UAE") == "UAE"
    assert _country_bucket("London, UK") == "Europe"
    assert _country_bucket("Remote") == "Remote"
    assert _country_bucket("") == ""


def test_status_mapping_values_are_valid():
    # Every mapped value must be in the tracker's Status dropdown list.
    valid = {"Discovered", "Shortlisted", "CV Prepared", "Awaiting Approval",
             "Applied", "Assessment", "Interview Scheduled", "Interview Completed",
             "Offer Received", "Rejected", "Withdrawn", "No Response", "Position Closed"}
    assert set(_STATUS_MAP.values()).issubset(valid)

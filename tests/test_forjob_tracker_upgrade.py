"""Builds the ForJob tracker and verifies the Phase-1 upgrades."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_tracker_builds_with_all_sheets_formulas_and_charts(tmp_path):
    from plugins.forjob_tracker import ForJobCreateTrackerTool
    out = tmp_path / "ForJob_Master_Job_Tracker.xlsx"
    res = ForJobCreateTrackerTool().execute(path=str(out))
    assert res["is_error"] is False, res["content"]
    assert out.is_file()

    from openpyxl import load_workbook
    wb = load_workbook(out)
    for sheet in (
        "Dashboard", "Job Applications", "Read Me", "Interview Preparation",
        "Follow-ups", "Company & Salary Research",
    ):
        assert sheet in wb.sheetnames

    dash = wb["Dashboard"]
    # Dashboard is now live, not blank.
    assert str(dash["B4"].value).startswith("=COUNTIF")
    assert len(dash._charts) >= 2  # status bar + country pie

    csr = wb["Company & Salary Research"]
    headers = [csr.cell(row=1, column=c).value for c in range(1, 12)]
    assert headers[0] == "Company"
    assert "Visa Sponsorship" in headers
    assert "Estimated Market Salary" in headers


def test_tracker_manifest_checksum_matches_source():
    """The edited plugin must still pass manifest/checksum verification."""
    src = ROOT / "plugins" / "forjob_tracker.py"
    manifest = json.loads((ROOT / "plugins" / "forjob_tracker.manifest.json").read_text())
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    assert digest == manifest["checksum_sha256"]


def test_tracker_create_rejects_out_of_home_path():
    """D-1 hardening: the plugin confines its output to the user's home folder
    (defense-in-depth, mirroring job_tracker_sync) and fails closed on a path
    outside it, writing nothing."""
    import os
    from plugins.forjob_tracker import ForJobCreateTrackerTool

    home = Path(os.path.expanduser("~")).resolve()
    outside = Path(home.anchor) / "forjob_tracker_should_be_blocked_D1.xlsx"
    res = ForJobCreateTrackerTool().execute(path=str(outside))
    assert res["is_error"] is True
    assert "home folder" in res["content"]
    assert not outside.exists()


def test_tracker_create_allows_in_home_path(tmp_path):
    """A path inside the home folder is still accepted (pytest tmp_path lives
    under the user's AppData\\Local\\Temp, i.e. inside home)."""
    from plugins.forjob_tracker import ForJobCreateTrackerTool

    out = tmp_path / "ForJob_in_home.xlsx"
    res = ForJobCreateTrackerTool().execute(path=str(out))
    assert res["is_error"] is False, res["content"]
    assert out.is_file()

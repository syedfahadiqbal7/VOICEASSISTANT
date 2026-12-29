"""Tests for the CV generator tool (Career Phase B).

No network and no real CV file needed. Verifies that the tool builds real
files from the saved profile, refuses to fabricate when the profile is empty,
never adds skills the user does not have, honours format selection, and keeps
output confined to the user's home folder.
"""
from __future__ import annotations

import pytest

from agent.career_profile import CareerProfileStore
from agent.tool_registry import ToolRegistry
from tools.cv_generator import CvGenerateTool, _linkedin_about, _skill_groups


def _populated_store(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {
            "full_name": "Verified Person",
            "headline": "Solution Architect | Payments",
            "location": "Dubai, UAE",
            "linkedin_url": "https://linkedin.com/in/verified",
        },
        "summary": "Senior .NET solution architect delivering payment platforms.",
        "current": {"title": "Solution Architect", "employer": "Acme Pay",
                     "responsibilities": ["Owned platform architecture across teams."]},
        "years_experience": 12,
        "skills": {
            "technical": ["C#", "ASP.NET Core", "SQL Server"],
            "architecture": ["Microservices", "Distributed Systems"],
        },
        "experience": [{
            "title": "Senior Engineer", "employer": "OldCo", "location": "Dubai",
            "start": "2015", "end": "2019",
            "highlights": ["Reduced latency by 30% across 12 services."],
        }],
        "certifications": ["Azure Solutions Architect Expert"],
        "education": [{"degree": "BSc Computer Science", "institution": "Uni", "year": "2012"}],
    })
    return store


def _tool(store, out_dir):
    tool = CvGenerateTool(store_factory=lambda: store)
    return tool


# ---- registration -----------------------------------------------------------

def test_registered_in_tool_registry():
    reg = ToolRegistry()
    assert reg.get("cv_generate") is not None


# ---- refuses to fabricate ---------------------------------------------------

def test_refuses_when_profile_empty(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(path=str(tmp_path / "out"))
    assert res["is_error"] is True
    assert "full_name" in res["content"]


def test_refuses_name_only_no_substance(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({"personal": {"full_name": "Someone"}})
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(path=str(tmp_path / "out"))
    assert res["is_error"] is True
    assert "summary" in res["content"].lower() or "experience" in res["content"].lower()


# ---- happy path -------------------------------------------------------------

def test_generates_all_formats(tmp_path):
    store = _populated_store(tmp_path)
    out = tmp_path / "cvout"
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="all", email="person@example.com", phone="+971 50 000 0000",
                       path=str(out))
    assert res["is_error"] is False, res["content"]

    files = sorted(p.name for p in out.iterdir())
    assert any(f.endswith(".docx") for f in files)
    assert any(f.endswith(".pdf") for f in files)
    assert any(f.endswith(".txt") for f in files)
    # Files are non-empty.
    for p in out.iterdir():
        assert p.stat().st_size > 0

    assert "LinkedIn headline" in res["content"]
    assert "Solution Architect" in res["content"]


def test_docx_contains_real_data_only(tmp_path):
    pytest.importorskip("docx")
    store = _populated_store(tmp_path)
    out = tmp_path / "cvout"
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="docx", email="person@example.com", path=str(out))
    assert res["is_error"] is False, res["content"]

    from docx import Document
    docx_file = next(p for p in out.iterdir() if p.suffix == ".docx")
    text = "\n".join(p.text for p in Document(str(docx_file)).paragraphs)

    assert "Verified Person" in text
    assert "ASP.NET Core" in text
    assert "person@example.com" in text
    # Never invents: a plausible skill the user does NOT have must not appear.
    assert "Kubernetes" not in text
    assert "Java" not in text


def test_linkedin_only_writes_single_txt(tmp_path):
    store = _populated_store(tmp_path)
    out = tmp_path / "cvout"
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="linkedin", path=str(out))
    assert res["is_error"] is False, res["content"]
    files = list(out.iterdir())
    assert len(files) == 1 and files[0].suffix == ".txt"
    content = files[0].read_text(encoding="utf-8")
    assert "LINKEDIN HEADLINE" in content
    assert "Solution Architect" in content


def test_note_when_no_contact(tmp_path):
    store = _populated_store(tmp_path)
    out = tmp_path / "cvout"
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="linkedin", path=str(out))
    assert "does not store email/phone" in res["content"]


# ---- validation / safety ----------------------------------------------------

def test_rejects_invalid_email(tmp_path):
    store = _populated_store(tmp_path)
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="linkedin", email="not-an-email", path=str(tmp_path / "o"))
    assert res["is_error"] is True
    assert "email" in res["content"].lower()


def test_rejects_unknown_format(tmp_path):
    store = _populated_store(tmp_path)
    tool = CvGenerateTool(store_factory=lambda: store)
    res = tool.execute(format="html", path=str(tmp_path / "o"))
    assert res["is_error"] is True
    assert "format" in res["content"].lower()


def test_rejects_path_outside_home(tmp_path):
    import os
    from pathlib import Path
    store = _populated_store(tmp_path)
    tool = CvGenerateTool(store_factory=lambda: store)
    # Build a path that is deterministically OUTSIDE the user's home folder
    # (its drive/anchor root), so the confinement check must reject it. No file
    # is written because the path is refused before any mkdir.
    home = Path(os.path.expanduser("~")).resolve()
    outside = Path(home.anchor) / "cv_escape_test_dir_xyz"
    res = tool.execute(format="linkedin", path=str(outside))
    assert res["is_error"] is True
    assert "home folder" in res["content"].lower()


# ---- unit: honesty of helpers ----------------------------------------------

def test_skill_groups_reorders_without_adding(tmp_path):
    store = _populated_store(tmp_path)
    profile = store.get_profile()
    groups = dict(_skill_groups(profile, "banking_payments"))
    # All returned technical skills are exactly the ones the user saved.
    assert set(groups["Technical"]) == {"C#", "ASP.NET Core", "SQL Server"}


def test_linkedin_about_uses_profile(tmp_path):
    store = _populated_store(tmp_path)
    about = _linkedin_about(store.get_profile())
    assert "12 years" in about
    assert "C#" in about

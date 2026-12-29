"""Tests for Career Phase 3 application prep: cover letter + application_prep.

Deterministic, honest (no fabricated salary/visa/notice), and the gated cover
letter stays inside the home folder and never submits anything.
"""
from pathlib import Path

import pytest

from agent.career_profile import CareerProfileStore


def _career(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "Verified Person", "headline": "Solution Architect",
                     "location": "Dubai, UAE", "linkedin_url": "https://linkedin.com/in/verified"},
        "summary": "Azure .NET solution architecture and technical leadership.",
        "current": {"title": "Solution Architect", "employer": "Acme"},
        "years_experience": 15,
        "skills": {"technical": ["C#", "ASP.NET Core", "Azure"], "architecture": ["Microservices"]},
        "experience": [{"title": "Solution Architect", "employer": "Acme",
                        "highlights": ["Led a microservices migration on Azure"]}],
        "projects": [{"name": "Payments Platform", "description": "Designed a PCI-compliant gateway"}],
        "preferences": {"preferred_locations": ["Dubai"], "willing_to_relocate": True,
                        "expected_salary": {"min": 300000, "max": 400000, "currency": "AED", "period": "year"}},
    })
    return store


# ------------------------------------------------------------ cover letter ---

def test_cover_letter_is_tailored_and_honest(tmp_path):
    from agent.cover_letter import build_cover_letter
    profile = _career(tmp_path).get_profile()
    letter = build_cover_letter(profile, {"title": "Solution Architect", "company": "Mashreq"},
                                email="me@example.com")
    assert "Verified Person" in letter            # real name + signature
    assert "Solution Architect" in letter          # role
    assert "Mashreq" in letter                     # company in greeting + body
    assert "Dear Mashreq Hiring Team," in letter
    assert "microservices migration" in letter.lower()  # real highlight, not invented
    assert "me@example.com" in letter              # contact passed in, not stored


def test_cover_letter_generic_without_job(tmp_path):
    from agent.cover_letter import build_cover_letter
    letter = build_cover_letter(_career(tmp_path).get_profile())
    assert "Dear Hiring Manager," in letter
    assert "this position" in letter


# ----------------------------------------------------- application answers ----

def test_application_answers_flag_missing_not_fabricated(tmp_path):
    from agent.cover_letter import build_application_answers
    answers = dict((q, (a, f)) for q, a, f in build_application_answers(_career(tmp_path).get_profile()))
    # Present in profile -> filled.
    assert answers["Expected salary"][1] is True
    assert answers["Willing to relocate"][0] == "Yes"
    # Absent -> explicitly flagged, never invented.
    assert answers["Notice period"][1] is False
    assert answers["Notice period"][0] == "[ADD TO YOUR PROFILE]"
    assert answers["Visa status"][1] is False


def test_application_pack_render_contains_sections(tmp_path):
    from agent.cover_letter import build_application_pack, render_application_pack
    pack = build_application_pack(_career(tmp_path).get_profile(),
                                 {"title": "Solution Architect", "company": "Mashreq"})
    text = render_application_pack(pack)
    assert "CHECKLIST" in text and "APPLICATION ANSWERS" in text and "COVER LETTER DRAFT" in text
    assert "never auto-submits" in text.lower()
    assert "Notice period" in text and "[ADD TO YOUR PROFILE]" in text


# ------------------------------------------------------------- the tools ------

def test_application_prep_tool_is_readonly(tmp_path):
    from tools.application_tools import ApplicationPrepTool
    store = _career(tmp_path)
    tool = ApplicationPrepTool(profile_store_factory=lambda: store)
    out = tool.execute(title="Solution Architect", company="Mashreq")
    assert not out.get("is_error")
    assert "Application prep" in out["content"]


def test_cover_letter_tool_text_format(tmp_path):
    from tools.application_tools import CoverLetterTool
    store = _career(tmp_path)
    tool = CoverLetterTool(profile_store_factory=lambda: store)
    out = tool.execute(title="Solution Architect", company="Mashreq", format="text")
    assert not out.get("is_error")
    assert "Verified Person" in out["content"]


def test_cover_letter_tool_writes_file_in_home(tmp_path):
    from tools.application_tools import CoverLetterTool
    store = _career(tmp_path)
    tool = CoverLetterTool(profile_store_factory=lambda: store)
    out = tool.execute(title="Solution Architect", company="Mashreq",
                       format="docx", path=str(tmp_path))
    assert not out.get("is_error"), out["content"]
    files = list(Path(tmp_path).glob("*.docx"))
    assert len(files) == 1 and files[0].stat().st_size > 0


def test_cover_letter_tool_rejects_out_of_home(tmp_path):
    from tools.application_tools import CoverLetterTool
    store = _career(tmp_path)
    tool = CoverLetterTool(profile_store_factory=lambda: store)
    outside = str(Path(Path.home().anchor) / "va_not_home_app")
    out = tool.execute(title="Role", format="docx", path=outside)
    assert out["is_error"] is True
    assert "home folder" in out["content"]


# ------------------------------------------------------ deterministic routing -

def test_outcome_routes_cover_letter_and_application_prep():
    from agent.outcome_compiler import OutcomeCompiler
    c = OutcomeCompiler()
    cl = c.compile("write a cover letter for a Solution Architect role at Mashreq")["steps"][0]
    assert cl["tool"] == "cover_letter"
    assert cl["arguments"]["title"] == "Solution Architect" and cl["arguments"]["company"] == "Mashreq"
    assert c.compile("prepare my application for the Mashreq job")["steps"][0]["tool"] == "application_prep"
    assert c.compile("application prep for job abc123xyz")["steps"][0]["arguments"]["job_id"] == "abc123xyz"
    # Interview prep is not hijacked by the new templates.
    assert c.compile("prep me for an interview")["steps"][0]["tool"] == "interview_prep"

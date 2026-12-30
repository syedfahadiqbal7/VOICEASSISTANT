"""Tests for Career Phase 2 foundation: job store, matcher, and job tools.

No network. The matcher is a pure function; the store and tools use temp,
injected encrypted stores.
"""
from __future__ import annotations

import pytest

from agent.career_profile import CareerProfileStore
from agent.job_store import JobStore, JobStoreError, compute_job_id
from agent.job_matcher import score_job
from agent.tool_registry import ToolRegistry
from tools.job_tools import JobScoreTool, JobSaveTool, JobListTool, JobSetStatusTool


def _profile(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "Verified Person",
                     "headline": "Solution Architect", "location": "Dubai, UAE"},
        "current": {"title": "Solution Architect", "employer": "Acme"},
        "years_experience": 15,
        "skills": {"technical": ["C#", "ASP.NET Core", "Azure", "SQL Server"],
                   "architecture": ["Microservices", "Distributed Systems"]},
        "preferences": {"preferred_locations": ["Dubai", "UAE"],
                        "willing_to_relocate": False,
                        "expected_salary": {"min": 300000, "max": 400000,
                                            "currency": "AED", "period": "year"}},
    })
    return store


# ---------------------------------------------------------------- matcher ----

def test_matcher_strong_fit(tmp_path):
    profile = _profile(tmp_path).get_profile()
    job = {
        "title": "Senior Solution Architect",
        "description": "Design microservices on Azure with C# and ASP.NET Core. "
                       "Architecture leadership for distributed systems.",
        "location": "Dubai, UAE",
        "salary_min": 320000, "salary_max": 420000, "currency": "AED",
    }
    res = score_job(profile, job)
    assert res["score"] >= 75
    assert "C#" in res["matched_skills"]
    assert "Azure" in res["matched_skills"]
    assert res["fit_reasons"]


def test_matcher_empty_profile_scores_low(tmp_path):
    empty = CareerProfileStore(tmp_path / "career.json").get_profile()
    res = score_job(empty, {"title": "Solution Architect", "description": "C# Azure"})
    assert res["score"] == 0.0
    assert res["matched_skills"] == []


def test_matcher_flags_salary_and_location_concerns(tmp_path):
    profile = _profile(tmp_path).get_profile()
    job = {
        "title": "Solution Architect",
        "description": "C# Azure microservices.",
        "location": "London, UK",
        "salary_min": 100000, "salary_max": 120000, "currency": "AED",
    }
    res = score_job(profile, job)
    joined = " ".join(res["concerns"]).lower()
    assert "location" in joined
    assert "salary" in joined


def test_matcher_overqualified_for_junior(tmp_path):
    profile = _profile(tmp_path).get_profile()
    res = score_job(profile, {"title": "Junior Developer",
                              "description": "Entry level C# role."})
    assert any("over-qualified" in c.lower() for c in res["concerns"])


def test_matcher_reports_gap_keywords(tmp_path):
    profile = _profile(tmp_path).get_profile()
    # JD emphasises a banking keyword the user does not have in skills.
    res = score_job(profile, {"title": "Payments Architect",
                              "description": "Must know ISO 8583 and EMV card issuance."})
    gaps = [g.lower() for g in res["missing_skills"]]
    assert "iso 8583" in gaps or "emv" in gaps


def test_matcher_is_deterministic(tmp_path):
    profile = _profile(tmp_path).get_profile()
    job = {"title": "Solution Architect", "description": "C# Azure", "location": "Dubai"}
    assert score_job(profile, job) == score_job(profile, job)


def test_matcher_missing_components_not_penalised(tmp_path):
    profile = _profile(tmp_path).get_profile()
    # Only title+description (no location/salary) — should still score on merit.
    res = score_job(profile, {"title": "Solution Architect",
                              "description": "C# ASP.NET Core Azure microservices distributed systems."})
    assert res["score"] >= 70


# ------------------------------------------------------------------ store ----

def test_store_add_list_and_dedup(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    j = {"source": "adzuna", "url": "https://x.com/jobs/1?utm=a",
         "title": "Solution Architect", "company": "Acme", "score": 80}
    a = store.add_or_update(j)
    # Same posting (url differs only by query) → update, not a new row.
    j2 = {"source": "adzuna", "url": "https://x.com/jobs/1?utm=DIFFERENT",
          "title": "Solution Architect", "company": "Acme", "score": 85}
    b = store.add_or_update(j2)
    assert a["id"] == b["id"]
    assert len(store.list_jobs()) == 1
    assert store.list_jobs()[0]["score"] == 85


def test_store_preserves_user_status_on_rediscovery(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    saved = store.add_or_update({"source": "adzuna", "url": "https://x/1", "title": "SA"})
    store.set_status(saved["id"], "applied", notes="Applied via portal")
    # Re-discovery with no status must not reset it.
    store.add_or_update({"source": "adzuna", "url": "https://x/1", "title": "SA", "score": 90})
    again = store.get(saved["id"])
    assert again["status"] == "applied"
    assert again["notes"] == "Applied via portal"
    assert again["score"] == 90


def test_store_encrypted_at_rest(tmp_path):
    path = tmp_path / "jobs.json"
    store = JobStore(path)
    store.add_or_update({"source": "manual", "title": "SecretRoleXYZ", "company": "AcmeCorp"})
    raw = path.read_bytes()
    assert b"SecretRoleXYZ" not in raw
    assert b"AcmeCorp" not in raw


def test_store_list_filters_and_counts(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add_or_update({"source": "s", "url": "u1", "title": "A", "score": 90})
    s2 = store.add_or_update({"source": "s", "url": "u2", "title": "B", "score": 40})
    store.set_status(s2["id"], "rejected")
    assert len(store.list_jobs(min_score=50)) == 1
    assert len(store.list_jobs(status="rejected")) == 1
    assert store.counts()["total"] == 2
    assert store.counts()["rejected"] == 1


def test_store_rejects_bad_status(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(ValueError):
        store.add_or_update({"source": "s", "title": "A", "status": "banana"})


def test_store_bulk_add(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    res = store.bulk_add([
        {"source": "s", "url": "u1", "title": "A"},
        {"source": "s", "url": "u2", "title": "B"},
        {"source": "s", "url": "u1", "title": "A again"},  # dup of u1
    ])
    assert res["added"] == 2
    assert res["updated"] == 1


def test_compute_job_id_stable():
    a = compute_job_id("adzuna", url="https://x/1?a=1")
    b = compute_job_id("adzuna", url="https://x/1?b=2")
    assert a == b  # query string ignored


# ------------------------------------------------------------------ tools ----

def test_tools_registered():
    reg = ToolRegistry()
    for name in ("job_score", "job_save", "job_list", "job_set_status"):
        assert reg.get(name) is not None, name


def _tools(tmp_path):
    prof = _profile(tmp_path)
    jobs = JobStore(tmp_path / "jobs.json")
    pf = lambda: prof       # noqa: E731
    jf = lambda: jobs       # noqa: E731
    return (JobScoreTool(pf, jf), JobSaveTool(pf, jf),
            JobListTool(pf, jf), JobSetStatusTool(pf, jf), jobs)


def test_job_score_tool_readonly(tmp_path):
    score, save, lst, setst, jobs = _tools(tmp_path)
    res = score.execute(title="Senior Solution Architect",
                        description="C# Azure microservices", location="Dubai")
    assert res["is_error"] is False
    assert "Match score" in res["content"]
    # Read-only: nothing persisted.
    assert jobs.counts()["total"] == 0


def test_job_save_then_list(tmp_path):
    score, save, lst, setst, jobs = _tools(tmp_path)
    r = save.execute(title="Solution Architect", company="Acme",
                     url="https://x/1", description="C# Azure", location="Dubai")
    assert r["is_error"] is False
    assert "Saved to job tracker" in r["content"]
    listing = lst.execute()
    assert listing["is_error"] is False
    assert "Solution Architect" in listing["content"]


def test_job_set_status_tool(tmp_path):
    score, save, lst, setst, jobs = _tools(tmp_path)
    save.execute(title="SA", url="https://x/1", description="C#")
    jid = jobs.list_jobs()[0]["id"]
    r = setst.execute(id=jid, status="applied", notes="done")
    assert r["is_error"] is False
    assert jobs.get(jid)["status"] == "applied"


def test_job_save_dedup(tmp_path):
    score, save, lst, setst, jobs = _tools(tmp_path)
    save.execute(title="SA", url="https://x/1", source="adzuna", description="C#")
    save.execute(title="SA", url="https://x/1", source="adzuna", description="C# Azure")
    assert jobs.counts()["total"] == 1


def test_job_score_tool_requires_input(tmp_path):
    score, *_ = _tools(tmp_path)
    assert score.execute()["is_error"] is True


def test_job_set_status_rejects_bad_status(tmp_path):
    score, save, lst, setst, jobs = _tools(tmp_path)
    save.execute(title="SA", url="https://x/1", description="C#")
    jid = jobs.list_jobs()[0]["id"]
    assert setst.execute(id=jid, status="banana")["is_error"] is True

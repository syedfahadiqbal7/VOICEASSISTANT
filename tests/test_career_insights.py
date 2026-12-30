"""Tests for career_insights (Phase 6 analytics) — deterministic, honest, read-only."""
import pytest

from agent.career_profile import CareerProfileStore


def _profile(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "Verified Person", "headline": "Solution Architect"},
        "years_experience": 15,
        "skills": {"technical": ["C#", "Azure", "ASP.NET Core"], "architecture": ["Microservices"]},
        "preferences": {"target_job_days": 60, "preferred_locations": ["Dubai"]},
    })
    return store


def _jobs():
    return [
        {"title": "Solution Architect", "company": "A", "status": "applied", "score": 92,
         "source": "adzuna", "description": "Azure microservices C# kubernetes terraform"},
        {"title": "Tech Lead", "company": "B", "status": "interested", "score": 80,
         "source": "jooble", "description": "C# leadership kubernetes"},
        {"title": "Junior Dev", "company": "C", "status": "new", "score": 30,
         "source": "adzuna", "description": "react frontend"},
        {"title": "Old role", "company": "D", "status": "rejected", "score": 50,
         "source": "email", "description": "cobol"},
    ]


def test_application_funnel_counts_and_rates():
    from agent.career_insights import application_funnel
    f = application_funnel(_jobs())
    assert f["total"] == 4
    assert f["applied"] == 1 and f["interested"] == 1 and f["rejected"] == 1
    assert f["applied_rate"] == 25          # 1/4
    assert f["engaged_rate"] == 50          # (applied+interested)/4
    statuses = dict(f["by_status"])
    assert statuses["applied"] == 1 and statuses["rejected"] == 1


def test_skills_gap_structure_excludes_terminal(tmp_path):
    from agent.career_insights import skills_gap
    g = skills_gap(_profile(tmp_path).get_profile(), _jobs())
    # rejected/archived roles are not scored.
    assert g["scored"] == 3
    assert isinstance(g["top_gaps"], list) and isinstance(g["top_strengths"], list)


def test_pipeline_snapshot(tmp_path):
    from agent.career_insights import pipeline_snapshot
    s = pipeline_snapshot(_profile(tmp_path).get_profile(), _jobs())
    assert s["total"] == 4
    assert s["avg_score"] == round((92 + 80 + 30 + 50) / 4)
    assert s["target_job_days"] == 60
    srcs = dict(s["sources"])
    assert srcs["adzuna"] == 2
    # Strong matches (>=75, non-terminal): A (92) and B (80), best first.
    assert [m["company"] for m in s["strong_matches"]] == ["A", "B"]


def test_build_and_render(tmp_path):
    from agent.career_insights import build_career_insights, render_career_insights
    text = render_career_insights(build_career_insights(_profile(tmp_path).get_profile(), _jobs()))
    assert "APPLICATION FUNNEL" in text and "SKILLS GAP" in text and "PIPELINE" in text
    assert "TOP MATCHES" in text
    assert "no external data" in text.lower()


def test_empty_pipeline(tmp_path):
    from agent.career_insights import build_career_insights, render_career_insights
    text = render_career_insights(build_career_insights(_profile(tmp_path).get_profile(), []))
    assert "no roles yet" in text.lower()
    assert "no jobs tracked yet" in text.lower()


def test_career_insights_tool_readonly(tmp_path):
    from tools.career_insights_tools import CareerInsightsTool

    class _Jobs:
        def list_jobs(self, limit=200):
            return _jobs()

    store = _profile(tmp_path)
    tool = CareerInsightsTool(profile_store_factory=lambda: store, job_store_factory=lambda: _Jobs())
    out = tool.execute()
    assert not out.get("is_error")
    assert "Career insights" in out["content"] and "APPLICATION FUNNEL" in out["content"]


def test_outcome_routes_insights():
    from agent.outcome_compiler import OutcomeCompiler
    c = OutcomeCompiler()
    for q in ("show my career insights", "what's my skills gap", "application funnel",
              "job search progress", "career dashboard"):
        assert c.compile(q)["steps"][0]["tool"] == "career_insights"
    # Not hijacked by unrelated "progress".
    assert c.compile("what is my progress on the report") is None

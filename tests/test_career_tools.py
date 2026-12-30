"""Tests for the Career Phase-1 host-side tools (no network, no real CV needed)."""
from __future__ import annotations

import base64

import pytest

from agent.career_profile import CareerProfileStore
from agent.tool_registry import ToolRegistry
from tools.career_profile_tools import CareerProfileShowTool, CareerProfileSetTool
from tools.cv_audit import CvAuditTool
import tools.github_analyzer as gh
from tools.github_analyzer import GitHubAnalyzeTool


# ---- career_profile_show / career_profile_set -------------------------------

def test_profile_set_then_show(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    factory = lambda: store  # noqa: E731 - shared instance for both tools
    setter = CareerProfileSetTool(store_factory=factory)
    shower = CareerProfileShowTool(store_factory=factory)

    res = setter.execute(fields={
        "personal": {"full_name": "Verified Person", "headline": "Solution Architect"},
        "skills": {"technical": [".NET", "C#"]},
    })
    assert res["is_error"] is False
    assert "Completeness" in res["content"]

    shown = shower.execute()
    assert shown["is_error"] is False
    assert "Solution Architect" in shown["content"]
    assert ".NET" in shown["content"]
    assert "Still missing" in shown["content"]  # not everything filled


def test_profile_set_accepts_json_string_and_rejects_empty(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    setter = CareerProfileSetTool(store_factory=lambda: store)
    assert setter.execute(fields='{"summary": "Hi"}')["is_error"] is False
    assert setter.execute(fields={})["is_error"] is True
    assert setter.execute(fields="not json")["is_error"] is True


def test_profile_set_rejects_secret(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    setter = CareerProfileSetTool(store_factory=lambda: store)
    res = setter.execute(fields={"summary": "key sk-abcdefghijklmnopqrstuvwxyz0123"})
    assert res["is_error"] is True
    assert "secret" in res["content"].lower()


# ---- cv_audit ---------------------------------------------------------------

_CV_TEXT = """Jane Doe
Solution Architect
jane.doe@example.com  +44 20 1234 5678

Summary
Senior .NET solution architect. Led delivery and designed microservices.

Experience
- Architected an Azure platform; reduced costs by 30% and improved latency.
- Implemented CI/CD with Docker across 12 services.

Skills
C#, ASP.NET Core, SQL Server, REST, Azure

Education
BSc Computer Science
"""


def test_cv_audit_reads_txt_and_reports(tmp_path):
    cv = tmp_path / "cv.txt"
    cv.write_text(_CV_TEXT, encoding="utf-8")
    res = CvAuditTool().execute(filepath=str(cv))
    assert res["is_error"] is False
    body = res["content"]
    assert "CV AUDIT" in body
    assert "ATS keyword coverage" in body
    assert "Structure" in body
    assert "Senior / architect readiness" in body
    # It found real signals present in the text.
    assert "OK" in body


def test_cv_audit_uses_saved_profile_skills(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({"skills": {"technical": ["C#", "Kubernetes", "Kafka"]}})
    cv = tmp_path / "cv.txt"
    cv.write_text(_CV_TEXT, encoding="utf-8")
    res = CvAuditTool(store_factory=lambda: store).execute(filepath=str(cv))
    assert "Your saved skills vs. this CV" in res["content"]
    # Kubernetes/Kafka are not in the CV text -> flagged as not shown.
    assert "Kubernetes" in res["content"] or "Kafka" in res["content"]


def test_cv_audit_missing_file():
    res = CvAuditTool().execute(filepath="C:/nope/does_not_exist.docx")
    assert res["is_error"] is True
    assert "not found" in res["content"].lower()


# ---- github_analyze (network mocked) ----------------------------------------

def _fake_api(monkeypatch):
    readme = base64.b64encode(
        b"# Demo\nThis project uses RAG and runs on Kubernetes. Dockerized services."
    ).decode()

    def fake_get(path_or_url, token):
        p = path_or_url
        if "/repos" in p and p.endswith("/repos?per_page=100&sort=pushed&type=owner"):
            return 200, [{
                "name": "payments-hub", "description": "Cards platform",
                "fork": False, "archived": False, "stargazers_count": 5,
                "pushed_at": "2026-01-02T00:00:00Z",
                "html_url": "https://github.com/u/payments-hub",
                "owner": {"login": "u"}, "default_branch": "main",
            }], {"x-ratelimit-remaining": "58"}
        if p.endswith("/languages"):
            return 200, {"C#": 9000, "TypeScript": 1000}, {}
        if "/git/trees/" in p:
            return 200, {"tree": [
                {"type": "blob", "path": "src/App.csproj"},
                {"type": "blob", "path": "Dockerfile"},
                {"type": "blob", "path": "tests/AppTests.cs"},
            ], "truncated": False}, {}
        if p.endswith("/readme"):
            return 200, {"encoding": "base64", "content": readme}, {}
        return 404, None, {}

    monkeypatch.setattr(gh, "_api_get", fake_get)


def test_github_analyze_verifies_and_flags(monkeypatch):
    _fake_api(monkeypatch)
    res = GitHubAnalyzeTool().execute(username_or_url="https://github.com/u", max_repos=3)
    assert res["is_error"] is False
    body = res["content"]
    assert "payments-hub" in body
    assert "C#" in body and "%" in body            # verified languages
    assert ".NET / C#" in body or "Docker" in body  # file evidence
    assert "Tests: present" in body
    # RAG + Kubernetes claimed in README but no code evidence -> flagged.
    assert "README claims without code evidence" in body
    assert "RAG" in body
    # Docker IS backed by a Dockerfile, so it must NOT be in the unverified list.
    flagged_line = next(l for l in body.splitlines() if "without code evidence" in l)
    assert "Docker" not in flagged_line


def test_github_analyze_bad_username():
    res = GitHubAnalyzeTool().execute(username_or_url="not a user!!")
    assert res["is_error"] is True


# ---- registration -----------------------------------------------------------

def test_career_tools_are_registered(monkeypatch):
    # Skip plugin loading (sandbox/network) — only check default host tools.
    monkeypatch.setattr(ToolRegistry, "_load_plugins", lambda self: None)
    registry = ToolRegistry(dry_run=True)
    names = {s["function"]["name"] for s in registry.get_openai_schemas()}
    for expected in ("career_profile_show", "career_profile_set", "cv_audit", "github_analyze"):
        assert registry.get(expected) is not None
        assert expected in names

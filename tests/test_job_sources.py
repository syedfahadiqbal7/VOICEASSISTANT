"""Tests for Career Phase 2 discovery sources (Adzuna / Jooble / email) and the
job_discover / job_sources_status tools. No real network — HTTP and mailbox
access are monkeypatched; secrets come only from env.
"""
from __future__ import annotations

import base64
import json

import pytest

from agent import job_sources as js
from agent.career_profile import CareerProfileStore
from agent.job_store import JobStore
from agent.tool_registry import ToolRegistry
from tools.job_tools import JobDiscoverTool, JobSourcesStatusTool


# ------------------------------------------------------------------ config ---

def test_config_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(js, "JOB_SOURCES_FILE", tmp_path / "none.json")
    cfg = js.load_config()
    assert cfg["adzuna"]["country"] == "gb"
    assert cfg["max_per_source"] == 20


def test_config_strips_secret_fields(tmp_path, monkeypatch, capsys):
    f = tmp_path / "job_sources.json"
    f.write_text(json.dumps({
        "adzuna": {"enabled": True, "country": "us", "app_key": "LEAKED"},
        "jooble": {"api_key": "LEAKED2"},
        "default_location": "Dubai",
    }), encoding="utf-8")
    monkeypatch.setattr(js, "JOB_SOURCES_FILE", f)
    cfg = js.load_config()
    assert cfg["adzuna"]["country"] == "us"
    assert cfg["default_location"] == "Dubai"
    assert "app_key" not in cfg["adzuna"]
    assert "api_key" not in cfg.get("jooble", {})
    assert "Ignoring key-like fields" in capsys.readouterr().out


def test_source_status_reflects_env(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_KEY", raising=False)
    monkeypatch.setenv("VOICEASSISTANT_JOOBLE_API_KEY", "k")
    by = {s["source"]: s for s in js.source_status({"adzuna": {"enabled": True},
                                                    "jooble": {"enabled": True},
                                                    "email": {"enabled": True}})}
    assert by["adzuna"]["configured"] is False
    assert by["jooble"]["configured"] is True
    assert by["email"]["configured"] is None


# ------------------------------------------------------------------ adzuna ---

def test_fetch_adzuna_normalizes(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_ID", "id")
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_KEY", "key")
    canned = {"results": [{
        "id": 42, "title": "Senior .NET Architect",
        "company": {"display_name": "Acme"},
        "location": {"display_name": "London, UK"},
        "redirect_url": "https://adzuna.example/job/42",
        "description": "C# Azure microservices", "salary_min": 90000, "salary_max": 110000,
        "created": "2026-12-20T10:00:00Z",
    }]}
    monkeypatch.setattr(js, "_request_json", lambda *a, **k: canned)
    jobs = js.fetch_adzuna("architect", "London", country="gb", limit=10)
    assert len(jobs) == 1
    j = jobs[0]
    assert j["source"] == "adzuna" and j["external_id"] == "42"
    assert j["company"] == "Acme" and j["salary_min"] == 90000
    assert j["url"].startswith("https://adzuna.example")


def test_fetch_adzuna_requires_keys(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_KEY", raising=False)
    with pytest.raises(js.JobSourceError):
        js.fetch_adzuna("x")


def test_fetch_adzuna_rejects_bad_country(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_ID", "id")
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_KEY", "key")
    with pytest.raises(js.JobSourceError):
        js.fetch_adzuna("x", country="ae")  # Adzuna has no UAE endpoint


# ------------------------------------------------------------------ jooble ---

def test_fetch_jooble_normalizes(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_JOOBLE_API_KEY", "k")
    canned = {"jobs": [{
        "id": "j1", "title": "Solution Architect", "company": "Beta",
        "location": "Dubai", "link": "https://jooble.example/j1",
        "snippet": "C# .NET banking", "salary": "AED 30000/mo", "updated": "2026-12-20",
    }]}
    monkeypatch.setattr(js, "_request_json", lambda *a, **k: canned)
    jobs = js.fetch_jooble("architect", "Dubai")
    assert len(jobs) == 1 and jobs[0]["source"] == "jooble"
    assert jobs[0]["salary_text"] == "AED 30000/mo"


def test_fetch_jooble_requires_key(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_JOOBLE_API_KEY", raising=False)
    with pytest.raises(js.JobSourceError):
        js.fetch_jooble("x")


# ------------------------------------------------------------ email parser ---

def test_parse_job_alert_html_extracts_and_dedups():
    body = (
        '<a href="https://indeed.com/viewjob?jk=abc">Senior Solution Architect</a>'
        '<a href="https://indeed.com/unsubscribe">Unsubscribe here</a>'
        '<a href="https://indeed.com/viewjob?jk=abc&utm=x">Senior Solution Architect</a>'
        '<a href="https://indeed.com/viewjob?jk=def">Lead Backend Engineer</a>'
    )
    jobs = js.parse_job_alert("alerts@indeed.com", "New jobs for you", body, "html")
    titles = [j["title"] for j in jobs]
    assert "Senior Solution Architect" in titles
    assert "Lead Backend Engineer" in titles
    assert titles.count("Senior Solution Architect") == 1  # deduped
    assert all(j["source"] == "email:indeed.com" for j in jobs)
    assert not any("Unsubscribe" in t for t in titles)


def test_parse_job_alert_ignores_non_job_links():
    body = '<a href="https://example.com/privacy">Privacy Policy</a>'
    assert js.parse_job_alert("x@y.com", "s", body, "html") == []


def test_parse_job_alert_plain_text():
    body = "Senior Cloud Architect\nhttps://jooble.org/jdp/12345\n"
    jobs = js.parse_job_alert("alerts@jooble.org", "Jobs", body, "text")
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Senior Cloud Architect"


# -------------------------------------------------- email_reader body fetch ---

def test_gmail_extract_body_prefers_html():
    from agent.email_reader import _gmail_extract_body, _b64url_decode
    html = '<a href="https://x/viewjob?jk=1">Architect</a>'
    data = base64.urlsafe_b64encode(html.encode()).decode().rstrip("=")
    payload = {"parts": [
        {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"plain").decode()}},
        {"mimeType": "text/html", "body": {"data": data}},
    ]}
    body = _gmail_extract_body(payload)
    assert body["type"] == "html"
    assert "viewjob" in body["content"]
    assert _b64url_decode(data) == html


def test_fetch_message_bodies_gmail(monkeypatch):
    import agent.email_reader as er
    html = '<a href="https://indeed.com/viewjob?jk=1">Senior Architect</a>'
    data = base64.urlsafe_b64encode(html.encode()).decode().rstrip("=")

    def fake_get_json(url, token, params=None, session=None):
        params = params or {}
        if params.get("format") == "full":
            return {"payload": {
                "headers": [{"name": "From", "value": "alerts@indeed.com"},
                            {"name": "Subject", "value": "New jobs"}],
                "parts": [{"mimeType": "text/html", "body": {"data": data}}],
            }}
        return {"messages": [{"id": "m1"}]}

    monkeypatch.setattr(er, "_get_json", fake_get_json)
    rows = er.fetch_message_bodies("google", "tok", query="job", max_messages=3)
    assert len(rows) == 1
    assert rows[0]["sender"] == "alerts@indeed.com"
    assert rows[0]["body_type"] == "html"
    assert "viewjob" in rows[0]["body"]


def test_fetch_email_alerts_no_mailbox(monkeypatch):
    import agent.email_reader as er
    monkeypatch.setattr(er, "connected_email_provider", lambda store: None)
    assert js.fetch_email_alerts(store=object()) == []


# ------------------------------------------------------------- discover() ----

def test_discover_reports_unconfigured(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_KEY", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_JOOBLE_API_KEY", raising=False)
    cfg = js._default_config()
    res = js.discover(["architect"], "Dubai", sources=["adzuna", "jooble"], config=cfg)
    assert res["sources"]["adzuna"]["status"] == "not_configured"
    assert res["sources"]["jooble"]["status"] == "not_configured"
    assert res["jobs"] == []


def test_discover_aggregates(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_ID", "id")
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_KEY", "key")
    monkeypatch.setattr(js, "fetch_adzuna",
                        lambda *a, **k: [{"source": "adzuna", "title": "A", "url": "u1"}])
    cfg = js._default_config()
    cfg["jooble"]["enabled"] = False
    cfg["email"]["enabled"] = False
    res = js.discover(["architect"], "London", sources=["adzuna", "jooble", "email"], config=cfg)
    assert res["sources"]["adzuna"]["status"] == "ok"
    assert res["sources"]["jooble"]["status"] == "disabled"
    assert res["sources"]["email"]["status"] == "disabled"
    assert len(res["jobs"]) == 1


# ---------------------------------------------------------------- tools -------

def _profile(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "P", "headline": "Solution Architect"},
        "current": {"title": "Solution Architect"},
        "years_experience": 15,
        "skills": {"technical": ["C#", "Azure"], "architecture": ["Microservices"]},
        "preferences": {"preferred_locations": ["Dubai"]},
    })
    return store


def test_tools_registered():
    reg = ToolRegistry()
    assert reg.get("job_discover") is not None
    assert reg.get("job_sources_status") is not None


def test_job_discover_tool_scores_and_saves(tmp_path, monkeypatch):
    prof = _profile(tmp_path)
    jobs = JobStore(tmp_path / "jobs.json")
    canned = {
        "jobs": [
            {"source": "adzuna", "title": "Senior Solution Architect",
             "company": "Acme", "url": "https://x/1",
             "description": "C# Azure microservices architecture", "location": "Dubai"},
        ],
        "sources": {"adzuna": {"status": "ok", "count": 1}},
    }
    monkeypatch.setattr(js, "discover", lambda *a, **k: canned)
    tool = JobDiscoverTool(lambda: prof, lambda: jobs)
    res = tool.execute(query="architect", location="Dubai", sources="adzuna")
    assert res["is_error"] is False
    assert "Saved: 1 new" in res["content"]
    assert "Top matches" in res["content"]
    stored = jobs.list_jobs()
    assert len(stored) == 1
    assert stored[0]["score"] is not None and stored[0]["score"] > 0


def test_job_discover_tool_needs_query_or_roles(tmp_path, monkeypatch):
    empty = CareerProfileStore(tmp_path / "career.json")
    jobs = JobStore(tmp_path / "jobs.json")
    monkeypatch.setattr(js, "discover", lambda *a, **k: {"jobs": [], "sources": {}})
    tool = JobDiscoverTool(lambda: empty, lambda: jobs)
    res = tool.execute()  # no query, empty profile → no target roles
    assert res["is_error"] is True
    assert "target roles" in res["content"].lower() or "role to search" in res["content"].lower()


def test_job_sources_status_tool(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_KEY", raising=False)
    tool = JobSourcesStatusTool()
    res = tool.execute()
    assert res["is_error"] is False
    assert "adzuna" in res["content"].lower()
    assert "environment variables only" in res["content"].lower()

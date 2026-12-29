"""Tests for the recurring job-discovery automation (Career Phase 2).

Covers the opt-in settings, the un-connectable-integration catalog fix, the
source-availability gate, the shared discover+score+store helper, the schedule
reconciliation (enable/disable + blockers) and the scheduled handler, including
the safety rule that it never writes the Excel tracker on a schedule.
"""
from types import SimpleNamespace

import pytest

import agent.scheduler as scheduler_module
import agent.scheduler_history as history_module
from agent import job_sources
from agent.automation_catalog import get_automation
from agent.career_profile import CareerProfileStore
from agent.conversation_manager import ConversationManager
from agent.job_discovery_automation import JOB_DISCOVERY_AUTOMATION
from agent.job_store import JobStore
from agent.scheduler import JobScheduler
from agent.user_profile import DEFAULT_PROFILE, UserProfileStore


# --------------------------------------------------------------- settings ----

def test_settings_registered_and_default_disabled():
    assert JOB_DISCOVERY_AUTOMATION.setting_key in DEFAULT_PROFILE["settings"]
    assert JOB_DISCOVERY_AUTOMATION.time_key in DEFAULT_PROFILE["settings"]
    assert DEFAULT_PROFILE["settings"][JOB_DISCOVERY_AUTOMATION.setting_key] is False
    assert JOB_DISCOVERY_AUTOMATION.weekdays == (0, 3)


def test_profile_accepts_job_discovery_settings(tmp_path):
    profile = UserProfileStore(tmp_path / "profile.json")
    profile.update_profile({"settings": {"job_discovery_enabled": True, "job_discovery_time": "06:45"}})
    saved = profile.get_profile()["settings"]
    assert saved["job_discovery_enabled"] is True
    assert saved["job_discovery_time"] == "06:45"


def test_profile_rejects_bad_job_discovery_time(tmp_path):
    profile = UserProfileStore(tmp_path / "profile.json")
    with pytest.raises(Exception):
        profile.update_profile({"settings": {"job_discovery_time": "99:99"}})


# ---------------------------------------------------------------- catalog ----

def test_catalog_drops_unconnectable_integration():
    defn = get_automation("job_search_mon_thu")
    assert "job_sources" not in defn.required_integrations
    assert defn.required_profile_fields == ("career.target_roles", "career.preferred_locations")
    assert defn.weekdays == (0, 3)


# -------------------------------------------------- any_source_available ----

def test_any_source_available_false_without_keys_or_mailbox(monkeypatch):
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_ADZUNA_APP_KEY", raising=False)
    monkeypatch.delenv("VOICEASSISTANT_JOOBLE_API_KEY", raising=False)
    monkeypatch.setattr("agent.email_reader.connected_email_provider", lambda store: None)
    cfg = {"adzuna": {"enabled": True}, "jooble": {"enabled": True}, "email": {"enabled": True}}
    assert job_sources.any_source_available(config=cfg, integration_store=SimpleNamespace()) is False


def test_any_source_available_true_with_adzuna_keys(monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_ID", "id")
    monkeypatch.setenv("VOICEASSISTANT_ADZUNA_APP_KEY", "key")
    assert job_sources.any_source_available(config={"adzuna": {"enabled": True}}) is True


# ------------------------------------------------------ discover_and_store ----

def _career(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "Verified Person",
                     "headline": "Solution Architect", "location": "Dubai, UAE"},
        "current": {"title": "Solution Architect", "employer": "Acme"},
        "years_experience": 15,
        "skills": {"technical": ["C#", "ASP.NET Core", "Azure", "SQL Server"],
                   "architecture": ["Microservices", "Distributed Systems"]},
        "preferences": {"preferred_locations": ["Dubai", "UAE"],
                        "expected_salary": {"min": 300000, "max": 400000,
                                            "currency": "AED", "period": "year"}},
    })
    return store


def _fake_hits():
    return {
        "jobs": [
            {"source": "adzuna", "external_id": "1", "title": "Solution Architect",
             "company": "ACME", "location": "Dubai", "url": "https://x/1",
             "description": "Azure .NET microservices solution architecture leadership"},
            {"source": "jooble", "external_id": "2", "title": "Junior Frontend Developer",
             "company": "Beta", "location": "Remote", "url": "https://x/2",
             "description": "Entry-level React and CSS only"},
        ],
        "sources": {"adzuna": {"status": "ok", "count": 1},
                    "jooble": {"status": "ok", "count": 1}},
    }


def test_discover_and_store_scores_saves_and_is_idempotent(tmp_path, monkeypatch):
    profile = _career(tmp_path).get_profile()
    store = JobStore(tmp_path / "jobs.json")
    monkeypatch.setattr(job_sources, "discover", lambda *a, **k: _fake_hits())

    res = job_sources.discover_and_store(profile, store, ["solution architect"], "Dubai")
    assert res["added"] == 2 and res["updated"] == 0
    # Scored and ranked: the architect role must outrank the junior frontend role.
    assert res["top"][0]["title"] == "Solution Architect"
    assert res["top"][0]["score"] >= res["top"][-1]["score"]
    assert all("score" in j for j in res["scored"])

    res2 = job_sources.discover_and_store(profile, store, ["solution architect"], "Dubai")
    assert res2["added"] == 0 and res2["updated"] == 2  # dedup, nothing new


# -------------------------------------------------- schedule reconciliation ----

def _manager(tmp_path, monkeypatch, profile):
    monkeypatch.setattr(scheduler_module, "SCHEDULE_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(history_module, "HISTORY_FILE", tmp_path / "execution-history.json")
    manager = object.__new__(ConversationManager)
    manager.profile = profile
    manager.integration_store = None
    manager.scheduler = JobScheduler()
    return manager


def _ready_profile(tmp_path):
    profile = UserProfileStore(tmp_path / "profile.json")
    profile.update_profile({
        "settings": {"personal_automations_enabled": True,
                     "timezone": "Asia/Dubai", "job_discovery_time": "08:00"},
        "career": {"target_roles": ["Solution Architect"],
                   "preferred_locations": ["Dubai"]},
    })
    return profile


def test_enable_and_disable_job_discovery_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(job_sources, "any_source_available", lambda **k: True)
    profile = _ready_profile(tmp_path)
    manager = _manager(tmp_path, monkeypatch, profile)

    enabled = manager.set_job_discovery_enabled(True)
    assert enabled["active"] is True
    job = next(j for j in manager.scheduler.list_jobs()
               if j["prompt"] == "__automation__:job_search_mon_thu")
    assert job["repeat"] == {
        "type": "calendar", "frequency": "weekly",
        "local_time": "08:00", "timezone": "Asia/Dubai", "weekdays": [0, 3],
    }
    assert profile.get_profile()["settings"]["job_discovery_enabled"] is True

    disabled = manager.set_job_discovery_enabled(False)
    assert disabled["active"] is False
    assert profile.get_profile()["settings"]["job_discovery_enabled"] is False


def test_enable_blocked_without_any_source(tmp_path, monkeypatch):
    monkeypatch.setattr(job_sources, "any_source_available", lambda **k: False)
    profile = _ready_profile(tmp_path)
    manager = _manager(tmp_path, monkeypatch, profile)

    with pytest.raises(RuntimeError, match="job source"):
        manager.set_job_discovery_enabled(True)
    assert manager.scheduler.list_jobs() == []
    assert profile.get_profile()["settings"]["job_discovery_enabled"] is False


def test_enable_blocked_without_career_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(job_sources, "any_source_available", lambda **k: True)
    profile = UserProfileStore(tmp_path / "profile.json")
    profile.update_profile({
        "settings": {"personal_automations_enabled": True, "timezone": "Asia/Dubai"},
    })
    manager = _manager(tmp_path, monkeypatch, profile)

    with pytest.raises(ValueError, match="career.target_roles"):
        manager.set_job_discovery_enabled(True)
    assert profile.get_profile()["settings"]["job_discovery_enabled"] is False


# ------------------------------------------------------ scheduled handler ----

def test_handler_discovers_reports_and_never_touches_excel(tmp_path, monkeypatch):
    class FakeCareer:
        def get_profile(self):
            return {"personal": {"headline": "Solution Architect"},
                    "preferences": {"preferred_locations": ["Dubai"]}}

        def target_roles(self):
            return ["Solution Architect"]

    monkeypatch.setattr("agent.career_profile.CareerProfileStore", lambda *a, **k: FakeCareer())
    monkeypatch.setattr("agent.job_store.JobStore", lambda *a, **k: object())
    captured = {}

    def fake_discover_and_store(profile, store, queries, location, **kw):
        captured["queries"] = queries
        captured["location"] = location
        return {"added": 2, "updated": 1,
                "sources": {"adzuna": {"status": "ok", "count": 2}},
                "top": [{"title": "Solution Architect", "company": "ACME",
                         "location": "Dubai", "score": 94.0},
                        {"title": "Architect", "company": "B", "location": "Remote",
                         "score": 70.0}]}

    monkeypatch.setattr(job_sources, "discover_and_store", fake_discover_and_store)

    manager = object.__new__(ConversationManager)
    manager.profile = None
    manager.integration_store = None
    transcript, statuses, speech = [], [], []
    manager._log = lambda _m: None
    manager.on_transcript = transcript.append
    manager.on_status = lambda m, _c=None: statuses.append(m)
    manager.on_speak = speech.append

    assert manager._run_job_discovery_automation() is True
    assert captured["queries"] == ["Solution Architect"]
    assert captured["location"] == "Dubai"
    joined = "\n".join(transcript)
    assert "[Job Discovery] 2 new, 1 updated" in joined
    assert "94%" in joined
    assert "sync jobs to tracker" in joined  # Excel stays manual, not auto-written
    assert any("2 new" in s for s in statuses)
    assert speech  # spoke because there were new roles


def test_scheduler_routes_job_discovery_prompt(tmp_path, monkeypatch):
    manager = object.__new__(ConversationManager)
    manager._log = lambda _m: None
    called = {}
    manager._run_job_discovery_automation = lambda: called.setdefault("ran", True) or True

    result = manager._on_scheduled_job({
        "id": "j", "execution_id": "e", "prompt": "__automation__:job_search_mon_thu",
    })
    assert result is True
    assert called.get("ran") is True

"""Validation, privacy and encryption tests for CareerProfileStore."""
from __future__ import annotations

import pytest

from agent.career_profile import CareerProfileError, CareerProfileStore


def test_defaults_and_completeness(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    profile = store.get_profile()
    assert profile["version"] == 1
    assert profile["preferences"]["work_mode"] == "any"
    report = store.completeness()
    assert report["percent_complete"] == 0
    assert "full_name" in report["missing"]
    assert store.context_snippet() == ""


def test_update_merges_and_is_encrypted(tmp_path):
    path = tmp_path / "career.json"
    store = CareerProfileStore(path)
    store.update_profile({
        "personal": {"full_name": "Verified Person", "headline": "Solution Architect"},
        "summary": "Senior engineer and architect.",
        "skills": {"technical": [".NET", "C#", "Azure"]},
        "years_experience": 12,
    })
    raw = path.read_bytes()
    # Encrypted at rest: no plaintext leakage.
    assert b"Verified Person" not in raw
    assert b"Solution Architect" not in raw

    reloaded = CareerProfileStore(path).get_profile()
    assert reloaded["personal"]["full_name"] == "Verified Person"
    assert reloaded["skills"]["technical"] == [".NET", "C#", "Azure"]
    assert reloaded["years_experience"] == 12
    assert reloaded["updated_at"]  # timestamp written

    snippet = store.context_snippet()
    assert "Solution Architect" in snippet
    assert ".NET" in snippet
    assert store.target_roles()[0] == "Solution Architect"


def test_rejects_unknown_sections_and_fields(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises(ValueError, match="Unknown profile sections"):
        store.update_profile({"nope": 1})
    with pytest.raises(ValueError, match="Unknown personal fields"):
        store.update_profile({"personal": {"ssn": "x"}})


@pytest.mark.parametrize("prefs", [
    {"work_mode": "teleport"},
    {"expected_salary": {"currency": "dollars"}},
    {"expected_salary": {"min": 200, "max": 100}},
])
def test_rejects_invalid_preferences(tmp_path, prefs):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises((ValueError, CareerProfileError)):
        store.update_profile({"preferences": prefs})


def test_rejects_secrets_and_id_numbers(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises(ValueError, match="secret"):
        store.update_profile({"summary": "token sk-abcdefghijklmnopqrstuvwxyz0123"})
    # A long government-ID / card-like number must never be storable.
    with pytest.raises(ValueError, match="secret"):
        store.update_profile({"preferences": {"work_authorization": ["784198012345671"]}})


def test_history_and_project_entries_validate(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises(ValueError, match="experience.title cannot be empty"):
        store.update_profile({"experience": [{"employer": "ACME"}]})
    with pytest.raises(ValueError, match="projects.name cannot be empty"):
        store.update_profile({"projects": [{"url": "https://x.y"}]})
    saved = store.update_profile({
        "experience": [{"title": "Architect", "employer": "ACME",
                        "highlights": ["Led platform migration"]}],
        "projects": [{"name": "Payments Hub", "url": "https://github.com/x/y",
                      "tech": ["C#", "Docker"]}],
        "education": [{"degree": "BSc CS", "institution": "Uni", "year": "2012"}],
        "certifications": ["Azure Solutions Architect"],
    })
    assert saved["experience"][0]["title"] == "Architect"
    assert saved["projects"][0]["tech"] == ["C#", "Docker"]
    assert store.completeness()["percent_complete"] > 0


def test_project_url_must_be_http(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises(ValueError, match="must start with http"):
        store.update_profile({"projects": [{"name": "X", "url": "ftp://bad"}]})


def test_regional_salary_and_target_days(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    saved = store.update_profile({"preferences": {
        "salary_expectations": [
            {"region": "UAE", "min": 25000, "max": 45000, "currency": "AED", "period": "month"},
            {"region": "Europe", "min": 90000, "currency": "EUR", "period": "year"},
        ],
        "target_job_days": 90,
    }})
    prefs = saved["preferences"]
    assert len(prefs["salary_expectations"]) == 2
    assert prefs["salary_expectations"][0]["currency"] == "AED"
    assert prefs["salary_expectations"][1]["max"] is None
    assert prefs["target_job_days"] == 90


@pytest.mark.parametrize("prefs", [
    {"salary_expectations": [{"region": "", "min": 1}]},          # empty region
    {"salary_expectations": [{"region": "UAE", "currency": "dirham"}]},  # bad currency
    {"salary_expectations": [{"region": "UAE", "min": 9, "max": 1}]},    # min>max
    {"target_job_days": 0},
    {"target_job_days": 5000},
])
def test_rejects_bad_regional_salary_and_days(tmp_path, prefs):
    store = CareerProfileStore(tmp_path / "career.json")
    with pytest.raises((ValueError, CareerProfileError)):
        store.update_profile({"preferences": prefs})


def test_replace_profile_resets_then_sets(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({"summary": "old", "certifications": ["A", "B"]})
    replaced = store.replace_profile({"summary": "new"})
    assert replaced["summary"] == "new"
    assert replaced["certifications"] == []  # reset to default

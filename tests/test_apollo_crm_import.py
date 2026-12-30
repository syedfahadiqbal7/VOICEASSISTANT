"""Tests for bounded, explicitly approved Apollo-to-CRM imports."""
from __future__ import annotations

import base64

import pytest

from agent.apollo_crm_import import ApolloCrmImporter, ApolloImportError
from agent.sales_crm import SalesCrmStore, WorkspaceAuthorizationError


class FakeApollo:
    def __init__(self, people, enriched=None):
        self.people = people
        self.enriched = enriched or {}
        self.search_calls = []
        self.enrichment_calls = []

    def search_people(self, **kwargs):
        self.search_calls.append(kwargs)
        return {"people": self.people}

    def enrich_person(self, *, person_id, confirm_credit_spend=False):
        self.enrichment_calls.append((person_id, confirm_credit_spend))
        return self.enriched.get(person_id, {})


def _setup(tmp_path, monkeypatch, *, authorized=True):
    monkeypatch.setenv(
        "VOICEASSISTANT_DATA_KEY",
        base64.urlsafe_b64encode(b"A" * 32).decode("ascii"),
    )
    store = SalesCrmStore(
        tmp_path / "history" / "sales_crm.json",
        authorize_workspace=lambda workspace, actor, action:
            authorized and workspace == "workspace-a" and actor == "actor-a"
            and action.startswith("crm."),
    )
    return store


def test_preview_is_sanitized_and_does_not_enrich_or_persist(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo([{
        "id": "person-1", "first_name": "Pat", "last_name_obfuscated": "S***",
        "title": "Architect", "has_email": True,
        "organization": {"name": "Example Inc"},
        "email": "must-not-be-returned@example.com",
    }])
    importer = ApolloCrmImporter(apollo, store)

    preview = importer.preview(workspace_id="workspace-a", actor_id="actor-a")

    assert preview == [{
        "person_id": "person-1", "first_name": "Pat", "title": "Architect",
        "organization": "Example Inc", "has_email": True,
    }]
    assert apollo.enrichment_calls == []
    assert store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="contacts",
    ) == []


def test_import_requires_explicit_credit_confirmation_before_enrichment(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo([{"id": "person-1"}])
    importer = ApolloCrmImporter(apollo, store)

    with pytest.raises(ApolloImportError, match="confirmation"):
        importer.import_selected(
            workspace_id="workspace-a", actor_id="actor-a",
            candidate_ids=["person-1"],
        )
    assert apollo.enrichment_calls == []


@pytest.mark.parametrize("ids", [
    [], [f"person-{index}" for index in range(11)],
    ["person-1", "person-1"], ["invalid/id"],
])
def test_import_selection_is_bounded_and_validated(tmp_path, monkeypatch, ids):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo([{"id": item} for item in ids if "/" not in item])
    importer = ApolloCrmImporter(apollo, store)
    with pytest.raises(ApolloImportError):
        importer.import_selected(
            workspace_id="workspace-a", actor_id="actor-a",
            candidate_ids=ids, confirm_credit_spend=True,
        )
    assert apollo.enrichment_calls == []


def test_import_only_enriches_fresh_search_ids_and_creates_contact_and_lead(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo(
        [{"id": "person-1"}],
        {"person-1": {"person": {
            "id": "person-1", "email": "Pat@Example.com",
            "first_name": "Pat", "last_name": "Smith", "title": "Architect",
            "organization": {
                "id": "org-1", "name": "Example Inc", "primary_domain": "example.com",
            },
        }}},
    )
    importer = ApolloCrmImporter(apollo, store)

    result = importer.import_selected(
        workspace_id="workspace-a", actor_id="actor-a",
        candidate_ids=["person-1"], confirm_credit_spend=True,
        titles=["Solution Architect"],
    )

    assert result == {
        "selected": 1, "imported": 1, "skipped_no_email": 0,
        "skipped_duplicate": 0, "skipped_invalid": 0,
    }
    assert apollo.enrichment_calls == [("person-1", True)]
    contacts = store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="contacts",
    )
    leads = store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="leads",
    )
    companies = store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="companies",
    )
    assert len(contacts) == len(leads) == len(companies) == 1
    assert contacts[0]["email"] == "pat@example.com"
    assert contacts[0]["company_id"] == companies[0]["id"]
    assert leads[0]["contact_id"] == contacts[0]["id"]


def test_import_skips_people_without_business_email(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo(
        [{"id": "person-1"}],
        {"person-1": {"person": {"id": "person-1", "email": None}}},
    )
    result = ApolloCrmImporter(apollo, store).import_selected(
        workspace_id="workspace-a", actor_id="actor-a",
        candidate_ids=["person-1"], confirm_credit_spend=True,
    )
    assert result["skipped_no_email"] == 1
    assert result["imported"] == 0
    assert store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="contacts",
    ) == []


def test_import_rejects_ids_not_in_fresh_search_without_spending_credits(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    apollo = FakeApollo([{"id": "different-person"}])
    with pytest.raises(ApolloImportError, match="current search"):
        ApolloCrmImporter(apollo, store).import_selected(
            workspace_id="workspace-a", actor_id="actor-a",
            candidate_ids=["person-1"], confirm_credit_spend=True,
        )
    assert apollo.enrichment_calls == []


def test_workspace_authorization_happens_before_provider_search(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "VOICEASSISTANT_DATA_KEY",
        base64.urlsafe_b64encode(b"A" * 32).decode("ascii"),
    )
    store = SalesCrmStore(tmp_path / "crm.json")
    apollo = FakeApollo([])
    with pytest.raises(WorkspaceAuthorizationError):
        ApolloCrmImporter(apollo, store).preview(
            workspace_id="workspace-a", actor_id="actor-a",
        )
    assert apollo.search_calls == []

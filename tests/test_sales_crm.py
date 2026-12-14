"""Tests for workspace-isolated encrypted Sales CRM storage."""
from __future__ import annotations

import base64

import pytest

from agent.data_protection import DataProtectionError, is_encrypted_bytes
from agent.sales_crm import (
    DuplicateCrmRecordError,
    SalesCrmStore,
    WorkspaceAuthorizationError,
    score_lead,
)


def _store(tmp_path, monkeypatch, allowed=None):
    monkeypatch.setenv(
        "VOICEASSISTANT_DATA_KEY",
        base64.urlsafe_b64encode(b"S" * 32).decode("ascii"),
    )
    grants = allowed if allowed is not None else {
        ("workspace-a", "actor-a"),
        ("workspace-b", "actor-b"),
    }

    def authorize(workspace_id, actor_id, action):
        return (workspace_id, actor_id) in grants and action.startswith("crm.")

    return SalesCrmStore(
        tmp_path / "history" / "sales_crm.json",
        authorize_workspace=authorize,
    )


def test_company_and_contact_records_are_encrypted_and_workspace_scoped(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    company = store.create_company(
        workspace_id="workspace-a", actor_id="actor-a",
        name="Example Inc", domain="EXAMPLE.COM.",
    )
    contact = store.create_contact(
        workspace_id="workspace-a", actor_id="actor-a",
        email="Person@Example.com", company_id=company["id"],
        first_name="Pat", source="apollo",
    )

    path = tmp_path / "history" / "sales_crm.json"
    assert is_encrypted_bytes(path.read_bytes())
    assert b"Person@example.com" not in path.read_bytes()
    assert contact["email"] == "person@example.com"
    assert store.list_records(
        workspace_id="workspace-a", actor_id="actor-a", entity="contacts",
    ) == [contact]
    assert store.list_records(
        workspace_id="workspace-b", actor_id="actor-b", entity="contacts",
    ) == []


def test_workspace_cannot_link_or_read_another_workspace_company(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    company = store.create_company(
        workspace_id="workspace-a", actor_id="actor-a", name="A Company",
    )
    with pytest.raises(ValueError, match="Company does not exist"):
        store.create_contact(
            workspace_id="workspace-b", actor_id="actor-b",
            email="person@other.com", company_id=company["id"],
        )
    assert store.list_records(
        workspace_id="workspace-b", actor_id="actor-b", entity="companies",
    ) == []


def test_workspace_authorization_is_mandatory_and_checked_per_operation(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "VOICEASSISTANT_DATA_KEY",
        base64.urlsafe_b64encode(b"S" * 32).decode("ascii"),
    )
    no_auth = SalesCrmStore(tmp_path / "no-auth.json")
    with pytest.raises(WorkspaceAuthorizationError):
        no_auth.list_records(
            workspace_id="workspace-a", actor_id="actor-a", entity="leads",
        )

    grants = {("workspace-a", "actor-a")}
    store = SalesCrmStore(
        tmp_path / "crm.json",
        authorize_workspace=lambda workspace, actor, action:
            (workspace, actor) in grants and action == "crm.company.create",
    )
    store.create_company(
        workspace_id="workspace-a", actor_id="actor-a", name="Allowed",
    )
    with pytest.raises(WorkspaceAuthorizationError):
        store.list_records(
            workspace_id="workspace-a", actor_id="actor-a", entity="companies",
        )


def test_duplicate_company_domain_and_contact_email_are_rejected_per_workspace(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.create_company(
        workspace_id="workspace-a", actor_id="actor-a",
        name="Example", domain="example.com",
    )
    with pytest.raises(DuplicateCrmRecordError):
        store.create_company(
            workspace_id="workspace-a", actor_id="actor-a",
            name="Duplicate", domain="EXAMPLE.COM",
        )
    contact = store.create_contact(
        workspace_id="workspace-a", actor_id="actor-a", email="Person@example.com",
    )
    with pytest.raises(DuplicateCrmRecordError):
        store.create_contact(
            workspace_id="workspace-a", actor_id="actor-a", email="person@example.com",
        )
    other_workspace_contact = store.create_contact(
        workspace_id="workspace-b", actor_id="actor-b", email="person@example.com",
    )
    assert contact["id"] != other_workspace_contact["id"]


def test_external_provider_ids_are_unique_within_entity_and_workspace(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.create_company(
        workspace_id="workspace-a", actor_id="actor-a", name="Example",
        external_ids={"apollo": "company-123"},
    )
    with pytest.raises(DuplicateCrmRecordError):
        store.create_company(
            workspace_id="workspace-a", actor_id="actor-a", name="Duplicate",
            external_ids={"apollo": "company-123"},
        )
    store.create_company(
        workspace_id="workspace-b", actor_id="actor-b", name="Separate",
        external_ids={"apollo": "company-123"},
    )


def test_lead_score_is_explainable_and_persisted(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    contact = store.create_contact(
        workspace_id="workspace-a", actor_id="actor-a", email="lead@example.com",
    )
    qualification = {
        "budget_confirmed": True,
        "authority_confirmed": True,
        "need_confirmed": True,
    }
    expected_score, expected_factors = score_lead(qualification)
    lead = store.create_lead(
        workspace_id="workspace-a", actor_id="actor-a",
        contact_id=contact["id"], source="apollo",
        qualification=qualification,
    )
    assert lead["score"] == expected_score == 65
    assert lead["score_factors"] == expected_factors
    updated = store.update_lead_qualification(
        workspace_id="workspace-a", actor_id="actor-a", lead_id=lead["id"],
        qualification={"timeline_confirmed": True, "company_fit_confirmed": True},
    )
    assert updated["score"] == 25
    assert {factor["factor"] for factor in updated["score_factors"]} == {
        "timeline_confirmed", "company_fit_confirmed",
    }


def test_lead_cannot_reference_contact_from_another_workspace(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    contact = store.create_contact(
        workspace_id="workspace-a", actor_id="actor-a", email="lead@example.com",
    )
    with pytest.raises(ValueError, match="Contact does not exist"):
        store.create_lead(
            workspace_id="workspace-b", actor_id="actor-b", contact_id=contact["id"],
        )


@pytest.mark.parametrize("domain", ["https://example.com", "example.com/path", "localhost", "bad domain"])
def test_company_domain_rejects_urls_paths_and_invalid_hostnames(tmp_path, monkeypatch, domain):
    store = _store(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="domain"):
        store.create_company(
            workspace_id="workspace-a", actor_id="actor-a",
            name="Bad Domain", domain=domain,
        )


def test_unsupported_qualification_and_provider_fields_are_rejected(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    contact = store.create_contact(
        workspace_id="workspace-a", actor_id="actor-a", email="lead@example.com",
    )
    with pytest.raises(ValueError, match="unsupported factors"):
        store.create_lead(
            workspace_id="workspace-a", actor_id="actor-a",
            contact_id=contact["id"], qualification={"guess": True},
        )
    with pytest.raises(ValueError, match="Qualification contains unsupported factors"):
        store.create_lead(
            workspace_id="workspace-a", actor_id="actor-a",
            contact_id=contact["id"], qualification=[],
        )
    with pytest.raises(ValueError, match="Apollo/HubSpot"):
        store.create_contact(
            workspace_id="workspace-a", actor_id="actor-a",
            email="other@example.com", external_ids={"salesforce": "x"},
        )


def test_corrupt_encrypted_crm_store_fails_closed(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.create_company(
        workspace_id="workspace-a", actor_id="actor-a", name="Example",
    )
    store.path.write_bytes(b"VAENC2-corrupt")
    with pytest.raises(DataProtectionError):
        store.list_records(
            workspace_id="workspace-a", actor_id="actor-a", entity="companies",
        )

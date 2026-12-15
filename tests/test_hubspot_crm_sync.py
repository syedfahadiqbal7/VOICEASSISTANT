"""HubSpot CRM synchronization tests."""
from __future__ import annotations

import pytest

from agent.hubspot_crm_sync import HubSpotCrmSynchronizer, HubSpotSyncError
from agent.hubspot_client import HubSpotApiError


class FakeCrm:
    def __init__(self, *, denied=False):
        self.denied = denied
        self.authorizations = []
        self.companies = [{
            "id": "local-co", "name": "Example Inc", "domain": "example.com",
        }]
        self.contacts = [{
            "id": "local-person", "email": "person@example.com",
            "first_name": "Pat", "last_name": "Lee", "title": "Architect",
            "company_id": "local-co",
        }]

    def authorize(self, **kwargs):
        self.authorizations.append(kwargs)
        if self.denied:
            raise PermissionError("denied")

    def list_records(self, *, entity, **kwargs):
        return list(self.companies if entity == "companies" else self.contacts)


class FakeCredentials:
    def __init__(self):
        self.calls = []

    def get_valid_tokens(self, **kwargs):
        self.calls.append(kwargs)
        return {"access_token": "workspace-token", "hub_id": "12345"}


class FakeClient:
    def __init__(self, *, company_matches=None, contact_matches=None, association_types=None):
        self.company_matches = company_matches or []
        self.contact_matches = contact_matches or []
        self.association_types = association_types or [{
            "category": "HUBSPOT_DEFINED", "typeId": 1, "label": None,
        }]
        self.calls = []
        self.closed = False

    def search_company_by_domain(self, domain):
        self.calls.append(("search_company", domain))
        return self.company_matches

    def search_contact_by_email(self, email):
        self.calls.append(("search_contact", email))
        return self.contact_matches

    def create_company(self, **kwargs):
        self.calls.append(("create_company", kwargs))
        return {"id": "remote-company"}

    def update_company(self, **kwargs):
        self.calls.append(("update_company", kwargs))
        return {"id": "remote-company"}

    def create_contact(self, **kwargs):
        self.calls.append(("create_contact", kwargs))
        return {"id": "remote-contact"}

    def update_contact(self, **kwargs):
        self.calls.append(("update_contact", kwargs))
        return {"id": "remote-contact"}

    def contact_company_association_types(self):
        self.calls.append(("association_types",))
        return self.association_types

    def associate_contact_company(self, **kwargs):
        self.calls.append(("associate", kwargs))
        return {"fromObjectId": "remote-contact", "toObjectId": "remote-company"}

    def close(self):
        self.closed = True


def _service(client, crm=None, credentials=None):
    crm = crm or FakeCrm()
    credentials = credentials or FakeCredentials()
    service = HubSpotCrmSynchronizer(
        crm, credentials, object(),
        client_factory=lambda token: client,
    )
    return service, crm, credentials


def test_sync_preview_is_read_only_and_reports_planned_actions():
    client = FakeClient()
    service, crm, credentials = _service(client)
    result = service.sync_workspace(workspace_id="w1", actor_id="a1")

    assert result["write_confirmed"] is False
    assert result["companies_planned_create"] == 1
    assert result["contacts_planned_create"] == 1
    assert result["companies_created"] == result["contacts_created"] == 0
    assert not any(call[0] in {"create_company", "create_contact", "associate"} for call in client.calls)
    assert client.closed
    assert crm.authorizations[0]["action"] == "crm.hubspot.sync"
    assert credentials.calls


def test_confirmed_sync_creates_company_contact_and_safe_association():
    client = FakeClient()
    service, _, _ = _service(client)
    result = service.sync_workspace(
        workspace_id="w1", actor_id="a1", confirm_write=True,
    )

    assert result["companies_created"] == 1
    assert result["contacts_created"] == 1
    assert result["associations_created"] == 1
    company_create = next(call[1] for call in client.calls if call[0] == "create_company")
    contact_create = next(call[1] for call in client.calls if call[0] == "create_contact")
    association = next(call[1] for call in client.calls if call[0] == "associate")
    assert company_create["confirm_write"] is True
    assert contact_create["properties"]["email"] == "person@example.com"
    assert association == {
        "contact_id": "remote-contact", "company_id": "remote-company",
        "association_type_id": 1, "confirm_write": True,
    }
    assert client.closed


def test_existing_records_are_updated_and_duplicate_matches_are_not_guessed():
    client = FakeClient(
        company_matches=[{"id": "remote-company"}],
        contact_matches=[{"id": "remote-contact"}],
    )
    service, _, _ = _service(client)
    result = service.sync_workspace(
        workspace_id="w1", actor_id="a1", confirm_write=True,
    )
    assert result["companies_updated"] == 1
    assert result["contacts_updated"] == 1
    assert result["associations_created"] == 1

    duplicate_client = FakeClient(
        company_matches=[{"id": "co1"}, {"id": "co2"}],
        contact_matches=[{"id": "p1"}, {"id": "p2"}],
    )
    service, _, _ = _service(duplicate_client)
    duplicate_result = service.sync_workspace(
        workspace_id="w1", actor_id="a1", confirm_write=True,
    )
    assert duplicate_result["ambiguous_matches"] == 2
    assert not any(call[0] in {"update_company", "update_contact", "associate"} for call in duplicate_client.calls)


def test_workspace_authorization_precedes_credentials_or_provider_calls():
    crm = FakeCrm(denied=True)
    credentials = FakeCredentials()
    client = FakeClient()
    service, _, _ = _service(client, crm=crm, credentials=credentials)
    with pytest.raises(PermissionError):
        service.sync_workspace(workspace_id="w1", actor_id="a1", confirm_write=True)
    assert credentials.calls == []
    assert client.calls == []
    assert not client.closed


def test_invalid_association_type_fails_closed_and_closes_client():
    client = FakeClient(association_types=[
        {"category": "HUBSPOT_DEFINED", "typeId": 1, "label": "Primary"},
        {"category": "HUBSPOT_DEFINED", "typeId": 2, "label": "Primary"},
    ])
    service, _, _ = _service(client)
    with pytest.raises(HubSpotSyncError, match="association type"):
        service.sync_workspace(workspace_id="w1", actor_id="a1", confirm_write=True)
    assert not any(call[0] == "associate" for call in client.calls)
    assert client.closed


def test_missing_email_skips_contact_and_missing_company_domain_skips_company():
    crm = FakeCrm()
    crm.companies[0]["domain"] = ""
    crm.contacts[0]["email"] = ""
    client = FakeClient()
    service, _, _ = _service(client, crm=crm)
    result = service.sync_workspace(workspace_id="w1", actor_id="a1")
    assert result["skipped_missing_identity"] == 2
    assert not any(call[0].startswith("search_") for call in client.calls)


def test_sync_preview_has_per_run_record_bounds():
    crm = FakeCrm()
    crm.companies = [
        {"id": f"co-{i}", "name": f"Company {i}", "domain": f"company{i}.example"}
        for i in range(101)
    ]
    crm.contacts = [
        {"id": f"person-{i}", "email": f"person{i}@example.com"}
        for i in range(251)
    ]
    client = FakeClient()
    service, _, _ = _service(client, crm=crm)
    result = service.sync_workspace(workspace_id="w1", actor_id="a1")
    assert result["companies_deferred"] == 1
    assert result["contacts_deferred"] == 1
    assert sum(call[0] == "search_company" for call in client.calls) == 100
    assert sum(call[0] == "search_contact" for call in client.calls) == 250

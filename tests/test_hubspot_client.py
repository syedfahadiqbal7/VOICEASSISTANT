"""HubSpot CRM client security and API contract tests."""
from __future__ import annotations

import json

import pytest
import requests

from agent.hubspot_client import (
    HubSpotApiError,
    HubSpotClient,
    HubSpotConfigurationError,
)


class FakeResponse:
    def __init__(self, payload=None, *, status=200, headers=None, chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks if chunks is not None else [json.dumps(payload or {}).encode()]
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse({"results": []})
        self.error = error
        self.calls = []
        self.closed = False

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.response

    def close(self):
        self.closed = True


def test_contact_search_uses_fixed_endpoint_bearer_and_email_filter():
    session = FakeSession(FakeResponse({"results": [{"id": "123"}]}))
    client = HubSpotClient("oauth-secret", session=session)
    result = client.search_contact_by_email("Person@Example.com")

    args, kwargs = session.calls[0]
    assert args == ("POST", "https://api.hubapi.com/crm/v3/objects/contacts/search")
    assert kwargs["headers"]["authorization"] == "Bearer oauth-secret"
    assert kwargs["json"]["filterGroups"][0]["filters"][0] == {
        "propertyName": "email", "operator": "EQ", "value": "person@example.com",
    }
    assert kwargs["allow_redirects"] is False
    assert kwargs["verify"] is True
    assert kwargs["stream"] is True
    assert result == [{"id": "123"}]


def test_company_search_normalizes_domain():
    session = FakeSession(FakeResponse({"results": [{"id": "c1"}]}))
    HubSpotClient("token", session=session).search_company_by_domain("Example.COM")
    assert session.calls[0][1]["json"]["filterGroups"][0]["filters"][0]["value"] == "example.com"


def test_contact_create_requires_explicit_write_approval():
    session = FakeSession(FakeResponse({"id": "1"}))
    client = HubSpotClient("token", session=session)
    with pytest.raises(ValueError, match="confirm_write"):
        client.create_contact(properties={"email": "p@example.com"})
    assert session.calls == []
    client.create_contact(
        properties={"email": "P@Example.com", "firstname": "Pat"},
        confirm_write=True,
    )
    args, kwargs = session.calls[0]
    assert args == ("POST", "https://api.hubapi.com/crm/v3/objects/contacts")
    assert kwargs["json"] == {"properties": {"email": "p@example.com", "firstname": "Pat"}}


def test_contact_update_validates_id_and_requires_confirmation():
    session = FakeSession(FakeResponse({"id": "123"}))
    client = HubSpotClient("token", session=session)
    with pytest.raises(ValueError):
        client.update_contact(contact_id="../evil", properties={"firstname": "X"}, confirm_write=True)
    with pytest.raises(ValueError, match="confirm_write"):
        client.update_contact(contact_id="123", properties={"firstname": "X"})
    assert session.calls == []
    client.update_contact(contact_id="123", properties={"firstname": "Pat"}, confirm_write=True)
    assert session.calls[0][0] == (
        "PATCH", "https://api.hubapi.com/crm/v3/objects/contacts/123",
    )


def test_company_create_and_update_require_domain_for_creation():
    session = FakeSession(FakeResponse({"id": "co1"}))
    client = HubSpotClient("token", session=session)
    with pytest.raises(ValueError, match="domain"):
        client.create_company(properties={"name": "Example"}, confirm_write=True)
    client.create_company(
        properties={"name": "Example Inc", "domain": "Example.COM"},
        confirm_write=True,
    )
    assert session.calls[0][1]["json"]["properties"]["domain"] == "example.com"
    client.update_company(
        company_id="co1", properties={"name": "Example Ltd"}, confirm_write=True,
    )
    assert session.calls[1][0] == (
        "PATCH", "https://api.hubapi.com/crm/v3/objects/companies/co1",
    )


@pytest.mark.parametrize("properties", [
    {"email": "not-an-email"},
    {"email": "a@example.com", "arbitrary_custom_property": "value"},
    {"email": "a@example.com", "firstname": {"unexpected": "object"}},
])
def test_contact_properties_reject_invalid_email_unapproved_fields_and_objects(properties):
    client = HubSpotClient("token", session=FakeSession())
    with pytest.raises(ValueError):
        client.create_contact(properties=properties, confirm_write=True)


def test_redirect_rejected_and_response_closed():
    response = FakeResponse(status=302, headers={"Location": "https://evil.example"})
    client = HubSpotClient("token", session=FakeSession(response))
    with pytest.raises(HubSpotApiError, match="redirect"):
        client.search_contact_by_email("a@example.com")
    assert response.closed


def test_http_error_is_sanitized_and_retry_after_is_available():
    response = FakeResponse(status=429, headers={"Retry-After": "20"})
    client = HubSpotClient("very-secret-token", session=FakeSession(response))
    with pytest.raises(HubSpotApiError) as error:
        client.search_contact_by_email("a@example.com")
    assert error.value.status_code == 429
    assert error.value.retry_after == "20"
    assert "very-secret-token" not in str(error.value)


def test_network_error_does_not_leak_token():
    session = FakeSession(error=requests.ConnectionError("very-secret-token"))
    client = HubSpotClient("very-secret-token", session=session)
    with pytest.raises(HubSpotApiError) as error:
        client.search_contact_by_email("a@example.com")
    assert "very-secret-token" not in str(error.value)


def test_response_size_and_shape_are_bounded():
    response = FakeResponse(chunks=[b"x" * 2048])
    client = HubSpotClient("token", session=FakeSession(response), max_response_bytes=1024)
    with pytest.raises(HubSpotApiError, match="size limit"):
        client.search_contact_by_email("a@example.com")
    assert response.closed

    for raw in (b"not-json", b"[]"):
        client = HubSpotClient("token", session=FakeSession(FakeResponse(chunks=[raw])))
        with pytest.raises(HubSpotApiError):
            client.search_contact_by_email("a@example.com")


def test_invalid_search_inputs_and_environment_are_not_accepted():
    client = HubSpotClient("token", session=FakeSession())
    for email in ("", "a@b", "https://evil.example"):
        with pytest.raises(ValueError):
            client.search_contact_by_email(email)
    for domain in ("https://evil.example", "not a domain"):
        with pytest.raises(ValueError):
            client.search_company_by_domain(domain)
    with pytest.raises(HubSpotConfigurationError):
        HubSpotClient("")


def test_session_close():
    session = FakeSession()
    HubSpotClient("token", session=session).close()
    assert session.closed


def test_contact_company_association_labels_use_fixed_v4_endpoint():
    session = FakeSession(FakeResponse({"results": [
        {"category": "HUBSPOT_DEFINED", "typeId": 1, "label": None},
    ]}))
    result = HubSpotClient("token", session=session).contact_company_association_types()
    assert result[0]["typeId"] == 1
    assert session.calls[0][0] == (
        "GET", "https://api.hubapi.com/crm/v4/associations/contacts/companies/labels",
    )


def test_contact_company_association_requires_explicit_approval_and_valid_ids():
    session = FakeSession(FakeResponse({"fromObjectId": "123", "toObjectId": "456"}))
    client = HubSpotClient("token", session=session)
    with pytest.raises(ValueError, match="confirm_write"):
        client.associate_contact_company(
            contact_id="123", company_id="456", association_type_id=1,
        )
    with pytest.raises(ValueError):
        client.associate_contact_company(
            contact_id="../bad", company_id="456", association_type_id=1,
            confirm_write=True,
        )
    with pytest.raises(ValueError):
        client.associate_contact_company(
            contact_id="123", company_id="456", association_type_id=0,
            confirm_write=True,
        )
    assert session.calls == []
    client.associate_contact_company(
        contact_id="123", company_id="456", association_type_id=1,
        confirm_write=True,
    )
    args, kwargs = session.calls[0]
    assert args == (
        "PUT",
        "https://api.hubapi.com/crm/v4/objects/contacts/123/associations/companies/456",
    )
    assert kwargs["json"] == [{
        "associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 1,
    }]

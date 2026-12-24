"""Apollo client contract and security-boundary tests."""
from __future__ import annotations

import json

import pytest
import requests

from agent.apollo_client import (
    ApolloApiError,
    ApolloClient,
    ApolloConfigurationError,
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
        self.response = response or FakeResponse({"people": []})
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


def test_search_uses_fixed_endpoint_api_key_and_safe_request_flags():
    session = FakeSession(FakeResponse({"people": [{"id": "p1"}]}))
    client = ApolloClient("secret-api-key", session=session)
    result = client.search_people(
        titles=["Solution Architect"], locations=["United Arab Emirates"],
        organization_domains=["Example.COM"], keywords="banking",
    )
    args, kwargs = session.calls[0]
    assert args == ("POST", "https://api.apollo.io/api/v1/mixed_people/api_search")
    assert kwargs["headers"]["x-api-key"] == "secret-api-key"
    assert kwargs["json"]["person_titles"] == ["Solution Architect"]
    assert kwargs["json"]["q_organization_domains_list"] == ["example.com"]
    assert kwargs["allow_redirects"] is False
    assert kwargs["verify"] is True
    assert kwargs["stream"] is True
    assert result["people"][0]["id"] == "p1"


def test_search_pages_are_bounded_and_stop_at_last_page():
    session = FakeSession(FakeResponse({
        "people": [{"id": "1"}], "pagination": {"total_pages": 1}
    }))
    client = ApolloClient("secret-api-key", session=session, max_pages=2)
    assert len(client.search_people_pages(pages=2)) == 1
    assert len(session.calls) == 1


@pytest.mark.parametrize("page,per_page", [(0, 25), (6, 25), (1, 101), (True, 25)])
def test_search_pagination_inputs_are_strict(page, per_page):
    client = ApolloClient("secret-api-key", session=FakeSession(), max_pages=5)
    with pytest.raises(ValueError):
        client.search_people(page=page, per_page=per_page)


def test_enrichment_requires_explicit_credit_confirmation_and_hides_pii_reveal():
    session = FakeSession(FakeResponse({"person": {"id": "p1"}}))
    client = ApolloClient("secret-api-key", session=session)
    with pytest.raises(ValueError, match="confirm_credit_spend"):
        client.enrich_person(email="person@example.com")
    client.enrich_person(email="person@example.com", confirm_credit_spend=True)
    args, kwargs = session.calls[0]
    assert args == ("POST", "https://api.apollo.io/api/v1/people/match")
    assert kwargs["params"]["email"] == "person@example.com"
    assert kwargs["params"]["reveal_personal_emails"] == "false"
    assert kwargs["params"]["reveal_phone_number"] == "false"
    assert kwargs["json"] is None
    assert kwargs["headers"]["cache-control"] == "no-cache"


def test_company_enrichment_requires_confirmation_and_normalizes_domain():
    session = FakeSession(FakeResponse({"organization": {"id": "o1"}}))
    client = ApolloClient("secret-api-key", session=session)
    with pytest.raises(ValueError, match="confirm_credit_spend"):
        client.enrich_company(domain="example.com")
    client.enrich_company(domain="Example.COM", confirm_credit_spend=True)
    assert session.calls[0][1]["params"] == {"domain": "example.com"}


def test_redirects_are_rejected_and_response_is_closed():
    response = FakeResponse(status=302, headers={"Location": "https://attacker.example"})
    client = ApolloClient("secret-api-key", session=FakeSession(response))
    with pytest.raises(ApolloApiError, match="redirect"):
        client.search_people()
    assert response.closed


def test_http_errors_are_sanitized_and_retry_after_is_preserved():
    response = FakeResponse(status=429, headers={"Retry-After": "30"})
    client = ApolloClient("secret-api-key", session=FakeSession(response))
    with pytest.raises(ApolloApiError) as error:
        client.search_people()
    assert error.value.status_code == 429
    assert error.value.retry_after == "30"
    assert "secret-api-key" not in str(error.value)


def test_network_errors_do_not_leak_request_details_or_api_key():
    session = FakeSession(error=requests.ConnectionError("secret-api-key leaked"))
    client = ApolloClient("secret-api-key", session=session)
    with pytest.raises(ApolloApiError) as error:
        client.search_people()
    assert "secret-api-key" not in str(error.value)


def test_response_size_is_bounded():
    response = FakeResponse(chunks=[b"x" * 2048])
    client = ApolloClient("secret-api-key", session=FakeSession(response), max_response_bytes=1024)
    with pytest.raises(ApolloApiError, match="size limit"):
        client.search_people()
    assert response.closed


def test_invalid_json_and_non_object_payload_are_rejected():
    for payload in (FakeResponse(chunks=[b"not-json"]), FakeResponse(chunks=[b"[]"])):
        client = ApolloClient("secret-api-key", session=FakeSession(payload))
        with pytest.raises(ApolloApiError):
            client.search_people()


def test_domain_and_filter_validation_blocks_url_injection():
    client = ApolloClient("secret-api-key", session=FakeSession())
    with pytest.raises(ValueError):
        client.search_people(organization_domains=["https://evil.example"])
    with pytest.raises(ValueError):
        client.search_people(titles=["x" * 201])


def test_environment_factory_requires_configured_secret(monkeypatch):
    monkeypatch.delenv("APOLLO_API_KEY", raising=False)
    with pytest.raises(ApolloConfigurationError):
        ApolloClient.from_environment()


def test_configuration_bounds_and_session_close():
    with pytest.raises(ApolloConfigurationError):
        ApolloClient("key", timeout=(0, 10))
    session = FakeSession()
    ApolloClient("secret-api-key", session=session).close()
    assert session.closed


def test_person_enrichment_accepts_apollo_person_id_from_search_results():
    session = FakeSession(FakeResponse({"person": {"id": "apollo-person-1"}}))
    client = ApolloClient("secret-api-key", session=session)
    client.enrich_person(person_id="apollo-person-1", confirm_credit_spend=True)
    args, kwargs = session.calls[0]
    assert args[0] == "POST"
    assert args[1].endswith("/api/v1/people/match")
    assert kwargs["params"]["id"] == "apollo-person-1"
    assert kwargs["json"] is None


def test_person_enrichment_rejects_missing_identity_even_with_credit_confirmation():
    client = ApolloClient("secret-api-key", session=FakeSession())
    with pytest.raises(ValueError, match="person_id"):
        client.enrich_person(confirm_credit_spend=True)

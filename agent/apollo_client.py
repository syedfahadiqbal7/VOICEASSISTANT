"""Bounded Apollo API client for lead discovery and explicit enrichment.

The client uses a fixed Apollo API origin, API-key authentication, strict request
shapes, bounded pagination/response sizes, no redirects, and opt-in credit use.
It never logs credentials or response bodies.
"""
from __future__ import annotations

import json
import os
from typing import Any, Mapping, Optional

import requests


_API_ROOT = "https://api.apollo.io"
_SEARCH_PATH = "/api/v1/mixed_people/api_search"
_PEOPLE_MATCH_PATH = "/api/v1/people/match"
_ORG_ENRICH_PATH = "/api/v1/organizations/enrich"
_MAX_RESPONSE_BYTES = 1_000_000
_MAX_PAGES = 10
_MAX_PER_PAGE = 100
_MAX_FILTER_TEXT = 200
_DEFAULT_TIMEOUT = (3.05, 15.0)


class ApolloError(RuntimeError):
    """Base error for Apollo integration failures."""


class ApolloConfigurationError(ApolloError):
    """Missing or invalid Apollo configuration."""


class ApolloApiError(ApolloError):
    """Sanitized Apollo HTTP/protocol error."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 retry_after: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class ApolloClient:
    """Small provider adapter; callers must explicitly approve credit-consuming enrichment."""

    def __init__(
        self,
        api_key: str,
        *,
        session: Optional[requests.Session] = None,
        timeout: tuple[float, float] = _DEFAULT_TIMEOUT,
        max_pages: int = 5,
        max_response_bytes: int = _MAX_RESPONSE_BYTES,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip() or len(api_key.strip()) > 512:
            raise ApolloConfigurationError("A valid Apollo API key is required")
        if (not isinstance(timeout, tuple) or len(timeout) != 2
                or any(type(value) not in (int, float) or value <= 0 or value > 60 for value in timeout)):
            raise ApolloConfigurationError("Timeout must contain positive connect/read values up to 60 seconds")
        if type(max_pages) is not int or not 1 <= max_pages <= _MAX_PAGES:
            raise ApolloConfigurationError("max_pages must be between 1 and 10")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= _MAX_RESPONSE_BYTES:
            raise ApolloConfigurationError("max_response_bytes must be between 1 KiB and 1 MB")
        self._api_key = api_key.strip()
        self._session = session or requests.Session()
        self._timeout = timeout
        self._max_pages = max_pages
        self._max_response_bytes = max_response_bytes

    @classmethod
    def from_environment(cls, **kwargs: Any) -> "ApolloClient":
        return cls(os.environ.get("APOLLO_API_KEY", ""), **kwargs)

    def search_people(
        self,
        *,
        titles: Optional[list[str]] = None,
        locations: Optional[list[str]] = None,
        organization_domains: Optional[list[str]] = None,
        keywords: str = "",
        page: int = 1,
        per_page: int = 25,
    ) -> dict[str, Any]:
        """Search Apollo people records. Search does not reveal email/phone data."""
        if type(page) is not int or not 1 <= page <= self._max_pages:
            raise ValueError(f"page must be between 1 and {self._max_pages}")
        if type(per_page) is not int or not 1 <= per_page <= _MAX_PER_PAGE:
            raise ValueError("per_page must be between 1 and 100")
        body: dict[str, Any] = {"page": page, "per_page": per_page}
        if titles is not None:
            body["person_titles"] = _string_list(titles, "titles")
        if locations is not None:
            body["person_locations"] = _string_list(locations, "locations")
        if organization_domains is not None:
            body["q_organization_domains_list"] = _domain_list(organization_domains)
        if keywords:
            body["q_keywords"] = _filter_text(keywords, "keywords")
        return self._request("POST", _SEARCH_PATH, json_body=body)

    def search_people_pages(
        self, *, pages: int = 1, per_page: int = 25, **filters: Any
    ) -> list[dict[str, Any]]:
        """Fetch a caller-selected, strictly bounded number of search pages."""
        if type(pages) is not int or not 1 <= pages <= self._max_pages:
            raise ValueError(f"pages must be between 1 and {self._max_pages}")
        results: list[dict[str, Any]] = []
        for page in range(1, pages + 1):
            payload = self.search_people(page=page, per_page=per_page, **filters)
            people = payload.get("people", [])
            if not isinstance(people, list):
                raise ApolloApiError("Apollo returned an invalid people collection")
            results.extend(item for item in people if isinstance(item, dict))
            pagination = payload.get("pagination")
            if isinstance(pagination, dict):
                total_pages = pagination.get("total_pages")
                if isinstance(total_pages, int) and total_pages <= page:
                    break
            if len(people) < per_page:
                break
        return results

    def enrich_person(
        self,
        *,
        person_id: str = "",
        email: str = "",
        linkedin_url: str = "",
        first_name: str = "",
        last_name: str = "",
        organization_name: str = "",
        domain: str = "",
        confirm_credit_spend: bool = False,
    ) -> dict[str, Any]:
        """Enrich one person; Apollo may charge 1–9 credits when data is returned.

        Apollo's People Match endpoint accepts identifying fields as query
        parameters. A person ID returned by People Search is sufficient.
        """
        if confirm_credit_spend is not True:
            raise ValueError("Person enrichment requires confirm_credit_spend=True")
        params: dict[str, str] = {
            "reveal_personal_emails": "false",
            "reveal_phone_number": "false",
        }
        if person_id:
            params["id"] = _filter_text(person_id, "person_id")
        for key, value in (
            ("email", email), ("linkedin_url", linkedin_url),
            ("first_name", first_name), ("last_name", last_name),
            ("organization_name", organization_name),
        ):
            if value:
                params[key] = _filter_text(value, key)
        if domain:
            params["domain"] = _domain_list([domain])[0]
        if not any(params.get(key) for key in ("id", "email", "linkedin_url", "first_name")):
            raise ValueError("Person enrichment requires person_id, email, LinkedIn URL, or first name")
        return self._request("POST", _PEOPLE_MATCH_PATH, params=params)

    def enrich_company(
        self, *, domain: str, confirm_credit_spend: bool = False
    ) -> dict[str, Any]:
        """Enrich one company; Apollo may charge a credit for this operation."""
        if confirm_credit_spend is not True:
            raise ValueError("Company enrichment requires confirm_credit_spend=True")
        normalized = _domain_list([domain])[0]
        return self._request("GET", _ORG_ENRICH_PATH, params={"domain": normalized})

    def close(self) -> None:
        self._session.close()

    def _request(
        self, method: str, path: str, *,
        json_body: Optional[Mapping[str, Any]] = None,
        params: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        # path is always a module constant; caller-controlled hosts/URLs are impossible.
        try:
            response = self._session.request(
                method,
                _API_ROOT + path,
                headers={
                    "x-api-key": self._api_key,
                    "accept": "application/json",
                    "content-type": "application/json",
                    "cache-control": "no-cache",
                },
                json=dict(json_body) if json_body is not None else None,
                params=dict(params) if params is not None else None,
                timeout=self._timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            )
        except requests.RequestException:
            raise ApolloApiError("Apollo request failed; check connectivity and provider configuration") from None

        try:
            if 300 <= response.status_code < 400:
                raise ApolloApiError("Apollo redirect was rejected", status_code=response.status_code)
            if response.status_code >= 400:
                retry_after = response.headers.get("Retry-After")
                safe_retry = retry_after[:64] if isinstance(retry_after, str) else None
                raise ApolloApiError(
                    f"Apollo request failed with HTTP {response.status_code}",
                    status_code=response.status_code,
                    retry_after=safe_retry,
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self._max_response_bytes:
                    raise ApolloApiError("Apollo response exceeded the configured size limit")
                chunks.append(chunk)
            raw = b"".join(chunks)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApolloApiError("Apollo returned invalid JSON") from None
            if not isinstance(payload, dict):
                raise ApolloApiError("Apollo returned an unsupported response shape")
            return payload
        finally:
            response.close()


def _filter_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > _MAX_FILTER_TEXT:
        raise ValueError(f"{field} must be non-empty text up to {_MAX_FILTER_TEXT} characters")
    return value.strip()


def _string_list(values: Any, field: str) -> list[str]:
    if not isinstance(values, list) or not values or len(values) > 25:
        raise ValueError(f"{field} must contain between 1 and 25 values")
    return [_filter_text(value, field) for value in values]


def _domain_list(values: Any) -> list[str]:
    items = _string_list(values, "domains")
    normalized = []
    for item in items:
        domain = item.casefold().rstrip(".")
        if len(domain) > 253 or "://" in domain or "/" in domain or not all(
            label and len(label) <= 63 and label[0].isalnum() and label[-1].isalnum()
            and all(char.isalnum() or char == "-" for char in label)
            for label in domain.split(".")
        ) or "." not in domain:
            raise ValueError("domains must be hostnames without schemes or paths")
        normalized.append(domain)
    return normalized

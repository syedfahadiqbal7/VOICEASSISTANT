"""Bounded HubSpot CRM v3 client with explicit write confirmation.

OAuth token acquisition/storage belongs to the workspace credential service. This
adapter accepts one short-lived access token per instance and never persists it.
All network destinations are fixed to HubSpot's API origin.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional

import requests


_API_ROOT = "https://api.hubapi.com"
_CONTACTS = "/crm/v3/objects/contacts"
_COMPANIES = "/crm/v3/objects/companies"
_MAX_RESPONSE_BYTES = 1_000_000
_DEFAULT_TIMEOUT = (3.05, 15.0)
_OBJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_PROPERTY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,99}$")


class HubSpotError(RuntimeError):
    """Base error for HubSpot integration failures."""


class HubSpotConfigurationError(HubSpotError):
    """Missing or invalid HubSpot adapter configuration."""


class HubSpotApiError(HubSpotError):
    """Sanitized HubSpot HTTP/protocol error."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 retry_after: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class HubSpotClient:
    """Workspace-scoped caller supplies the token; adapter never stores credentials."""

    def __init__(
        self,
        access_token: str,
        *,
        session: Optional[requests.Session] = None,
        timeout: tuple[float, float] = _DEFAULT_TIMEOUT,
        max_response_bytes: int = _MAX_RESPONSE_BYTES,
    ) -> None:
        if not isinstance(access_token, str) or not access_token.strip() or len(access_token.strip()) > 4096:
            raise HubSpotConfigurationError("A valid HubSpot OAuth access token is required")
        if (not isinstance(timeout, tuple) or len(timeout) != 2
                or any(type(value) not in (int, float) or value <= 0 or value > 60 for value in timeout)):
            raise HubSpotConfigurationError("Timeout must contain positive connect/read values up to 60 seconds")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= _MAX_RESPONSE_BYTES:
            raise HubSpotConfigurationError("max_response_bytes must be between 1 KiB and 1 MB")
        self._access_token = access_token.strip()
        self._session = session or requests.Session()
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes

    def search_contact_by_email(self, email: str) -> list[dict[str, Any]]:
        normalized = _email(email)
        payload = self._request("POST", _CONTACTS + "/search", json_body={
            "filterGroups": [{"filters": [{
                "propertyName": "email", "operator": "EQ", "value": normalized,
            }]}],
            "properties": ["email", "firstname", "lastname", "jobtitle"],
            "limit": 2,
        })
        return _results(payload)

    def search_company_by_domain(self, domain: str) -> list[dict[str, Any]]:
        normalized = _domain(domain)
        payload = self._request("POST", _COMPANIES + "/search", json_body={
            "filterGroups": [{"filters": [{
                "propertyName": "domain", "operator": "EQ", "value": normalized,
            }]}],
            "properties": ["name", "domain", "website"],
            "limit": 2,
        })
        return _results(payload)

    def create_contact(
        self, *, properties: Mapping[str, Any], confirm_write: bool = False
    ) -> dict[str, Any]:
        _require_write_confirmation(confirm_write)
        validated = _contact_properties(properties)
        return self._request("POST", _CONTACTS, json_body={"properties": validated})

    def update_contact(
        self, *, contact_id: str, properties: Mapping[str, Any],
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        _require_write_confirmation(confirm_write)
        identifier = _object_id(contact_id)
        validated = _contact_properties(properties, require_email=False)
        return self._request("PATCH", _CONTACTS + "/" + identifier,
                             json_body={"properties": validated})

    def create_company(
        self, *, properties: Mapping[str, Any], confirm_write: bool = False
    ) -> dict[str, Any]:
        _require_write_confirmation(confirm_write)
        validated = _company_properties(properties)
        return self._request("POST", _COMPANIES, json_body={"properties": validated})

    def update_company(
        self, *, company_id: str, properties: Mapping[str, Any],
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        _require_write_confirmation(confirm_write)
        identifier = _object_id(company_id)
        validated = _company_properties(properties, require_domain=False)
        return self._request("PATCH", _COMPANIES + "/" + identifier,
                             json_body={"properties": validated})

    def contact_company_association_types(self) -> list[dict[str, Any]]:
        """Return HubSpot-defined contact-to-company association labels."""
        payload = self._request("GET", "/crm/v4/associations/contacts/companies/labels")
        results = payload.get("results", [])
        if not isinstance(results, list) or len(results) > 100:
            raise HubSpotApiError("HubSpot returned invalid contact-company association types")
        if any(not isinstance(item, dict) for item in results):
            raise HubSpotApiError("HubSpot returned an invalid association type")
        return results

    def associate_contact_company(
        self, *, contact_id: str, company_id: str, association_type_id: int,
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        _require_write_confirmation(confirm_write)
        contact = _object_id(contact_id)
        company = _object_id(company_id)
        if type(association_type_id) is not int or not 1 <= association_type_id <= 2_147_483_647:
            raise ValueError("HubSpot association type ID is invalid")
        return self._request(
            "PUT",
            f"/crm/v4/objects/contacts/{contact}/associations/companies/{company}",
            json_body=[{
                "associationCategory": "HUBSPOT_DEFINED",
                "associationTypeId": association_type_id,
            }],
        )

    def close(self) -> None:
        self._session.close()

    def _request(
        self, method: str, path: str, *,
        json_body: Any = None,
    ) -> dict[str, Any]:
        # path is a module constant plus a validated object ID; no caller URL is accepted.
        try:
            response = self._session.request(
                method, _API_ROOT + path,
                headers={
                    "authorization": "Bearer " + self._access_token,
                    "accept": "application/json",
                    "content-type": "application/json",
                },
                json=json_body,
                timeout=self._timeout,
                allow_redirects=False,
                stream=True,
                verify=True,
            )
        except requests.RequestException:
            raise HubSpotApiError("HubSpot request failed; check connectivity and provider configuration") from None

        try:
            if 300 <= response.status_code < 400:
                raise HubSpotApiError("HubSpot redirect was rejected", status_code=response.status_code)
            if response.status_code >= 400:
                retry_after = response.headers.get("Retry-After")
                safe_retry = retry_after[:64] if isinstance(retry_after, str) else None
                raise HubSpotApiError(
                    f"HubSpot request failed with HTTP {response.status_code}",
                    status_code=response.status_code, retry_after=safe_retry,
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self._max_response_bytes:
                    raise HubSpotApiError("HubSpot response exceeded the configured size limit")
                chunks.append(chunk)
            try:
                payload = json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise HubSpotApiError("HubSpot returned invalid JSON") from None
            if not isinstance(payload, dict):
                raise HubSpotApiError("HubSpot returned an unsupported response shape")
            return payload
        finally:
            response.close()


def _require_write_confirmation(value: bool) -> None:
    if value is not True:
        raise ValueError("HubSpot CRM writes require confirm_write=True")


def _object_id(value: Any) -> str:
    if not isinstance(value, str) or not _OBJECT_ID_RE.fullmatch(value):
        raise ValueError("HubSpot object ID is invalid")
    return value


def _email(value: Any) -> str:
    if not isinstance(value, str) or len(value.strip()) > 254:
        raise ValueError("A valid contact email is required")
    normalized = value.strip().casefold()
    if not _EMAIL_RE.fullmatch(normalized):
        raise ValueError("A valid contact email is required")
    return normalized


def _domain(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("A valid company domain is required")
    normalized = value.strip().casefold().rstrip(".")
    labels = normalized.split(".")
    if len(normalized) > 253 or len(labels) < 2 or any(
        not label or len(label) > 63 or not label[0].isalnum()
        or not label[-1].isalnum()
        or any(not (char.isalnum() or char == "-") for char in label)
        for label in labels
    ):
        raise ValueError("A valid company domain is required")
    return normalized


def _properties(value: Mapping[str, Any], *, allowed: set[str]) -> dict[str, str]:
    if not isinstance(value, Mapping) or not value or len(value) > 20:
        raise ValueError("CRM properties must contain between 1 and 20 fields")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _PROPERTY_RE.fullmatch(key) or key not in allowed:
            raise ValueError("Unsupported HubSpot CRM property")
        if not isinstance(item, (str, int, float, bool)) or item is None:
            raise ValueError("HubSpot property values must be scalar strings, numbers, or booleans")
        rendered = str(item).strip()
        if len(rendered) > 5000:
            raise ValueError("HubSpot property value exceeds the size limit")
        result[key] = rendered
    return result


def _contact_properties(
    value: Mapping[str, Any], *, require_email: bool = True
) -> dict[str, str]:
    result = _properties(value, allowed={
        "email", "firstname", "lastname", "jobtitle", "phone", "website",
        "lifecyclestage", "hs_lead_status",
    })
    if require_email:
        if "email" not in result:
            raise ValueError("Contact creation requires an email property")
        result["email"] = _email(result["email"])
    elif "email" in result:
        result["email"] = _email(result["email"])
    return result


def _company_properties(
    value: Mapping[str, Any], *, require_domain: bool = True
) -> dict[str, str]:
    result = _properties(value, allowed={
        "name", "domain", "website", "phone", "industry", "city",
        "state", "country", "description",
    })
    if require_domain:
        if "domain" not in result:
            raise ValueError("Company creation requires a domain property")
        result["domain"] = _domain(result["domain"])
    elif "domain" in result:
        result["domain"] = _domain(result["domain"])
    return result


def _results(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    results = payload.get("results", [])
    if not isinstance(results, list) or len(results) > 100:
        raise HubSpotApiError("HubSpot returned an invalid CRM search result collection")
    if any(not isinstance(item, dict) for item in results):
        raise HubSpotApiError("HubSpot returned an invalid CRM record")
    return results

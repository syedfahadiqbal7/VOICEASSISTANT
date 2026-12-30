"""Explicit, bounded Apollo prospect import into the workspace-scoped CRM.

Search results are treated as previews only. A selected person is enriched only
after explicit credit-spend confirmation; only records with a valid business
email are persisted. Provider payloads are never stored wholesale.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from agent.apollo_client import ApolloApiError
from agent.sales_crm import (
    DuplicateCrmRecordError,
    SalesCrmStore,
    WorkspaceAuthorizationError,
)


_MAX_IMPORT = 10
_PERSON_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class ApolloImportError(RuntimeError):
    """Invalid or unsafe Apollo-to-CRM import request."""


class ApolloCrmImporter:
    """Coordinates discovery and explicit, credit-bounded CRM imports."""

    def __init__(self, apollo_client: Any, crm_store: SalesCrmStore) -> None:
        self._apollo = apollo_client
        self._crm = crm_store

    def preview(
        self, *, workspace_id: str, actor_id: str, **filters: Any
    ) -> list[dict[str, Any]]:
        """Return a sanitized, non-persisted prospect preview; search is zero-credit."""
        self._crm.authorize(
            workspace_id=workspace_id, actor_id=actor_id, action="crm.contact.create"
        )
        payload = self._apollo.search_people(per_page=25, page=1, **filters)
        people = payload.get("people", [])
        if not isinstance(people, list):
            raise ApolloApiError("Apollo returned an invalid people collection")
        return [candidate for item in people if (candidate := _preview_candidate(item))]

    def import_selected(
        self,
        *,
        workspace_id: str,
        actor_id: str,
        candidate_ids: list[str],
        confirm_credit_spend: bool = False,
        **filters: Any,
    ) -> dict[str, int]:
        """Enrich and import at most ten IDs from a fresh, authorized search.

        Each selected ID consumes at most one People Match call. Search IDs are
        revalidated against a fresh result before any credit-consuming request.
        """
        self._crm.authorize(
            workspace_id=workspace_id, actor_id=actor_id, action="crm.contact.create"
        )
        if confirm_credit_spend is not True:
            raise ApolloImportError("Explicit confirmation is required before Apollo enrichment")
        if not isinstance(candidate_ids, list) or not 1 <= len(candidate_ids) <= _MAX_IMPORT:
            raise ApolloImportError("Select between 1 and 10 prospects per import")
        if any(not isinstance(item, str) or not _PERSON_ID_RE.fullmatch(item) for item in candidate_ids):
            raise ApolloImportError("Every selected Apollo person ID must be valid")
        if len(set(candidate_ids)) != len(candidate_ids):
            raise ApolloImportError("Duplicate Apollo person IDs are not allowed")

        payload = self._apollo.search_people(per_page=100, page=1, **filters)
        people = payload.get("people", [])
        if not isinstance(people, list):
            raise ApolloApiError("Apollo returned an invalid people collection")
        eligible = {
            item.get("id"): item for item in people
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        if any(person_id not in eligible for person_id in candidate_ids):
            raise ApolloImportError("A selected prospect is no longer in the current search results")

        imported = 0
        skipped_no_email = 0
        skipped_duplicate = 0
        skipped_invalid = 0

        for person_id in candidate_ids:
            result = self._apollo.enrich_person(
                person_id=person_id, confirm_credit_spend=True
            )
            person = result.get("person") if isinstance(result, dict) else None
            if not isinstance(person, dict):
                skipped_invalid += 1
                continue
            email = person.get("email")
            if not isinstance(email, str) or not _EMAIL_RE.fullmatch(email.strip()):
                skipped_no_email += 1
                continue

            organization = person.get("organization")
            organization = organization if isinstance(organization, dict) else {}
            company_id = None
            company_name = _safe_text(
                organization.get("name") or person.get("organization_name"), 200
            )
            domain = _safe_domain(
                organization.get("primary_domain") or organization.get("domain")
            )
            organization_id = organization.get("id")
            if company_name:
                try:
                    company = self._crm.create_company(
                        workspace_id=workspace_id,
                        actor_id=actor_id,
                        name=company_name,
                        domain=domain,
                        source="apollo",
                        external_ids={"apollo": organization_id}
                        if isinstance(organization_id, str) and organization_id.strip()
                        else None,
                    )
                    company_id = company["id"]
                except DuplicateCrmRecordError:
                    # Do not guess a company relationship by name/domain; leave it
                    # unlinked rather than risk associating a contact incorrectly.
                    company_id = None

            try:
                contact = self._crm.create_contact(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    email=email,
                    first_name=_safe_text(person.get("first_name"), 100),
                    last_name=_safe_text(person.get("last_name"), 100),
                    company_id=company_id or "",
                    title=_safe_text(person.get("title"), 160),
                    source="apollo",
                    external_ids={"apollo": person_id},
                )
            except DuplicateCrmRecordError:
                skipped_duplicate += 1
                continue

            try:
                self._crm.create_lead(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    contact_id=contact["id"],
                    source="apollo",
                    external_ids={"apollo": person_id},
                )
            except DuplicateCrmRecordError:
                # Contact remains valid in CRM; avoid duplicating a lead.
                skipped_duplicate += 1
                continue
            imported += 1

        return {
            "selected": len(candidate_ids),
            "imported": imported,
            "skipped_no_email": skipped_no_email,
            "skipped_duplicate": skipped_duplicate,
            "skipped_invalid": skipped_invalid,
        }


def _preview_candidate(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    person_id = item.get("id")
    if not isinstance(person_id, str) or not _PERSON_ID_RE.fullmatch(person_id):
        return None
    organization = item.get("organization")
    organization = organization if isinstance(organization, dict) else {}
    return {
        "person_id": person_id,
        "first_name": _safe_text(item.get("first_name"), 100),
        "title": _safe_text(item.get("title"), 160),
        "organization": _safe_text(
            organization.get("name") or item.get("organization_name"), 200
        ),
        "has_email": item.get("has_email") is True,
    }


def _safe_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _safe_domain(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip().casefold().rstrip(".")
    if len(candidate) > 253 or "://" in candidate or "/" in candidate:
        return ""
    labels = candidate.split(".")
    if len(labels) < 2 or any(
        not label or len(label) > 63 or not label[0].isalnum()
        or not label[-1].isalnum()
        or any(not (char.isalnum() or char == "-") for char in label)
        for label in labels
    ):
        return ""
    return candidate

"""Explicit, workspace-scoped synchronization from the local CRM to HubSpot.

Searches are read-only. Every remote mutation requires an explicit caller
confirmation, and ambiguous provider matches are never guessed or auto-linked.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from agent.hubspot_client import HubSpotClient, HubSpotError
from agent.hubspot_oauth import HubSpotCredentialStore, HubSpotOAuthClient
from agent.sales_crm import SalesCrmStore


_OBJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_COMPANIES_PER_RUN = 100
_MAX_CONTACTS_PER_RUN = 250


class HubSpotSyncError(RuntimeError):
    """Sanitized HubSpot synchronization failure."""


class HubSpotCrmSynchronizer:
    """Push workspace CRM companies/contacts to one connected HubSpot portal."""

    def __init__(
        self,
        crm_store: SalesCrmStore,
        credential_store: HubSpotCredentialStore,
        oauth: HubSpotOAuthClient,
        *,
        client_factory: Callable[[str], Any] = HubSpotClient,
    ) -> None:
        self._crm = crm_store
        self._credentials = credential_store
        self._oauth = oauth
        self._client_factory = client_factory

    def sync_workspace(
        self, *, workspace_id: str, actor_id: str,
        confirm_write: bool = False,
    ) -> dict[str, int | bool | str]:
        """Preview by default; create/update/associate only after explicit approval."""
        self._crm.authorize(
            workspace_id=workspace_id, actor_id=actor_id, action="crm.hubspot.sync"
        )
        if type(confirm_write) is not bool:
            raise ValueError("confirm_write must be a boolean")

        tokens = self._credentials.get_valid_tokens(
            workspace_id=workspace_id, actor_id=actor_id, oauth=self._oauth,
        )
        access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
        hub_id = tokens.get("hub_id", "") if isinstance(tokens, dict) else ""
        if not isinstance(access_token, str) or not access_token.strip():
            raise HubSpotSyncError("Workspace HubSpot credentials are incomplete")

        client = self._client_factory(access_token)
        counts: dict[str, int | bool | str] = {
            "hub_id": str(hub_id)[:64],
            "write_confirmed": confirm_write,
            "companies_created": 0,
            "companies_planned_create": 0,
            "companies_planned_update": 0,
            "companies_updated": 0,
            "contacts_created": 0,
            "contacts_planned_create": 0,
            "contacts_planned_update": 0,
            "contacts_updated": 0,
            "associations_created": 0,
            "associations_planned": 0,
            "ambiguous_matches": 0,
            "skipped_missing_identity": 0,
            "skipped_unmapped_company": 0,
            "association_failures": 0,
            "companies_deferred": 0,
            "contacts_deferred": 0,
        }
        try:
            companies = self._crm.list_records(
                workspace_id=workspace_id, actor_id=actor_id, entity="companies"
            )
            contacts = self._crm.list_records(
                workspace_id=workspace_id, actor_id=actor_id, entity="contacts"
            )
            counts["companies_deferred"] = max(0, len(companies) - _MAX_COMPANIES_PER_RUN)
            counts["contacts_deferred"] = max(0, len(contacts) - _MAX_CONTACTS_PER_RUN)
            companies = companies[:_MAX_COMPANIES_PER_RUN]
            contacts = contacts[:_MAX_CONTACTS_PER_RUN]
            remote_companies: dict[str, str] = {}
            for company in companies:
                domain = _text(company.get("domain"), 253).casefold().rstrip(".")
                name = _text(company.get("name"), 200)
                if not domain or not name:
                    counts["skipped_missing_identity"] += 1
                    continue
                matches = client.search_company_by_domain(domain)
                if len(matches) > 1:
                    counts["ambiguous_matches"] += 1
                    continue
                if matches:
                    remote_id = _remote_id(matches[0])
                    if not remote_id:
                        counts["ambiguous_matches"] += 1
                        continue
                    remote_companies[str(company.get("id", ""))] = remote_id
                    if confirm_write:
                        client.update_company(
                            company_id=remote_id,
                            properties={"name": name, "domain": domain},
                            confirm_write=True,
                        )
                        counts["companies_updated"] += 1
                    else:
                        counts["companies_planned_update"] += 1
                elif confirm_write:
                    created = client.create_company(
                        properties={"name": name, "domain": domain},
                        confirm_write=True,
                    )
                    remote_id = _remote_id(created)
                    if not remote_id:
                        raise HubSpotSyncError("HubSpot company creation returned an invalid record ID")
                    remote_companies[str(company.get("id", ""))] = remote_id
                    counts["companies_created"] += 1
                else:
                    counts["companies_planned_create"] += 1

            association_type_id: int | None = None
            association_types_loaded = False
            for contact in contacts:
                email = _text(contact.get("email"), 254).casefold()
                if not email or "@" not in email:
                    counts["skipped_missing_identity"] += 1
                    continue
                matches = client.search_contact_by_email(email)
                if len(matches) > 1:
                    counts["ambiguous_matches"] += 1
                    continue
                properties = {
                    key: value for key, value in {
                        "firstname": _text(contact.get("first_name"), 100),
                        "lastname": _text(contact.get("last_name"), 100),
                        "jobtitle": _text(contact.get("title"), 160),
                    }.items() if value
                }
                if matches:
                    remote_contact_id = _remote_id(matches[0])
                    if not remote_contact_id:
                        counts["ambiguous_matches"] += 1
                        continue
                    if confirm_write and properties:
                        client.update_contact(
                            contact_id=remote_contact_id, properties=properties,
                            confirm_write=True,
                        )
                        counts["contacts_updated"] += 1
                    elif properties:
                        counts["contacts_planned_update"] += 1
                elif confirm_write:
                    created = client.create_contact(
                        properties={"email": email, **properties}, confirm_write=True,
                    )
                    remote_contact_id = _remote_id(created)
                    if not remote_contact_id:
                        raise HubSpotSyncError("HubSpot contact creation returned an invalid record ID")
                    counts["contacts_created"] += 1
                else:
                    counts["contacts_planned_create"] += 1
                    continue

                local_company_id = contact.get("company_id")
                if not local_company_id:
                    continue
                remote_company_id = remote_companies.get(str(local_company_id))
                if not remote_company_id:
                    counts["skipped_unmapped_company"] += 1
                    continue
                if not confirm_write:
                    counts["associations_planned"] += 1
                    continue
                if not association_types_loaded:
                    association_types = client.contact_company_association_types()
                    default_types = [
                        item for item in association_types
                        if item.get("category") == "HUBSPOT_DEFINED"
                        and item.get("label") in (None, "")
                        and type(item.get("typeId")) is int
                        and item["typeId"] > 0
                    ]
                    if len(default_types) != 1:
                        raise HubSpotSyncError(
                            "HubSpot default contact-company association type is missing or ambiguous"
                        )
                    association_type_id = default_types[0]["typeId"]
                    association_types_loaded = True
                try:
                    client.associate_contact_company(
                        contact_id=remote_contact_id,
                        company_id=remote_company_id,
                        association_type_id=association_type_id,
                        confirm_write=True,
                    )
                    counts["associations_created"] += 1
                except HubSpotError:
                    counts["association_failures"] += 1
            return counts
        finally:
            client.close()


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _remote_id(record: Any) -> str:
    if not isinstance(record, dict):
        return ""
    value = record.get("id")
    return value if isinstance(value, str) and _OBJECT_ID_RE.fullmatch(value) else ""

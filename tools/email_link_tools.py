"""Host-side, read-only email<->tracker linker (Career).

``email_job_link`` reads recent recruiter mail (bounded, read-only), classifies it,
and correlates each message with the local job store by company, then reports
matches and SUGGESTED status updates. It never sends mail, writes the job store,
touches the Excel tracker, or changes any status \u2014 suggested changes are applied
only when the user runs the gated job_set_status command shown.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .base import BaseTool

_MAX_MESSAGES = 20
_DEFAULT_MESSAGES = 15
_MAX_DAYS = 60
_DEFAULT_DAYS = 30
_MAX_QUERY_CHARS = 200


class EmailJobLinkTool(BaseTool):
    def __init__(self, integration_store_factory: Optional[Callable[[], Any]] = None,
                 profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._store_factory = integration_store_factory
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory
        self._store = None

    @property
    def name(self) -> str:
        return "email_job_link"

    @property
    def description(self) -> str:
        return ("Read-only: scan recent recruiter emails and link each to a tracked job "
                "by company, reporting matches, companies not yet tracked, and suggested "
                "status updates. It changes nothing \u2014 apply a suggestion yourself with the "
                "job_set_status command it prints (which asks for approval).")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional sender/keyword filter."},
                "max_results": {"type": "integer",
                                "description": f"Emails to scan (1-{_MAX_MESSAGES}, default {_DEFAULT_MESSAGES})."},
                "newer_than_days": {"type": "integer",
                                    "description": f"Only emails newer than N days (1-{_MAX_DAYS}, default {_DEFAULT_DAYS})."},
            },
            "required": [],
        }

    def _get_store(self):
        if self._store is None:
            if self._store_factory is not None:
                self._store = self._store_factory()
            else:
                from agent.integration_registry import IntegrationConnectionStore
                self._store = IntegrationConnectionStore()
        return self._store

    def _profile(self) -> Dict[str, Any]:
        try:
            if self._profile_factory is not None:
                return self._profile_factory().get_profile()
            from agent.career_profile import CareerProfileStore
            return CareerProfileStore().get_profile()
        except Exception:
            return {}

    def _jobs(self):
        try:
            if self._job_factory is not None:
                return self._job_factory().list_jobs(limit=200)
            from agent.job_store import JobStore
            return JobStore().list_jobs(limit=200)
        except Exception:
            return []

    @staticmethod
    def _clamp(value: Any, default: int, low: int, high: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(low, min(parsed, high))

    def execute(self, query: str = "", max_results: int = _DEFAULT_MESSAGES,
                newer_than_days: int = _DEFAULT_DAYS, **_ignored) -> Dict[str, Any]:
        from agent.email_reader import (
            EmailReaderError, connected_email_provider, ensure_access_token,
            fetch_message_bodies,
        )
        from agent import recruiter_mail
        from agent.email_job_link import build_link_report, render_link_report

        max_results = self._clamp(max_results, _DEFAULT_MESSAGES, 1, _MAX_MESSAGES)
        newer_than_days = self._clamp(newer_than_days, _DEFAULT_DAYS, 1, _MAX_DAYS)
        query = str(query or "").strip()[:_MAX_QUERY_CHARS]

        try:
            store = self._get_store()
            provider = connected_email_provider(store)
        except Exception:
            provider = None
        if not provider:
            return {"content": ("No email account is connected, so there is nothing to link. "
                                "Connect one first (read-only): say 'connect email google' or "
                                "'connect email microsoft'."), "is_error": False}

        try:
            token = ensure_access_token(store, provider)
            emails = fetch_message_bodies(provider, token, query=query,
                                          max_messages=max_results, newer_than_days=newer_than_days)
        except EmailReaderError as error:
            return {"content": f"I couldn't read your {provider} mailbox: {error}", "is_error": False}
        except Exception:
            return {"content": "I couldn't read your mailbox due to an unexpected error.", "is_error": False}

        items = recruiter_mail.triage(emails, self._profile())
        if not items:
            return {"content": (f"No recruiter or career emails found in the last "
                                f"{newer_than_days} day(s) to link."), "is_error": False}

        report = build_link_report(items, self._jobs())
        return {"content": render_link_report(report), "is_error": False}

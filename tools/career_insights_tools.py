"""Host-side career-analytics tool (Phase 6, read-only).

career_insights reads the Master Career Profile and the local job store and returns
an application funnel, skills-gap analysis and a pipeline snapshot. Read-only: no
file writes, no network, no submission.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .base import BaseTool


class CareerInsightsTool(BaseTool):
    def __init__(self, profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory

    @property
    def name(self) -> str:
        return "career_insights"

    @property
    def description(self) -> str:
        return ("Analyse your job search: application funnel (by status), skills gap "
                "(skills most often missing across your tracked roles), and a pipeline "
                "snapshot (totals, average match, sources, top matches). Read-only; uses "
                "only your profile and tracked jobs.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    def _profile(self):
        if self._profile_factory is not None:
            return self._profile_factory()
        from agent.career_profile import CareerProfileStore
        return CareerProfileStore()

    def _jobs(self):
        if self._job_factory is not None:
            return self._job_factory()
        from agent.job_store import JobStore
        return JobStore()

    def execute(self, **kwargs) -> Dict[str, Any]:
        try:
            profile = self._profile().get_profile()
        except Exception as exc:
            return {"content": f"Could not read your career profile: {exc}", "is_error": True}
        try:
            jobs = self._jobs().list_jobs(limit=200)
        except Exception:
            jobs = []
        from agent.career_insights import build_career_insights, render_career_insights
        return {"content": render_career_insights(build_career_insights(profile, jobs))}

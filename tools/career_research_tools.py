"""Host-side company-research and offer-evaluation tools (Career gap).

Both are READ-ONLY: they read the Master Career Profile (and, for research, the
local job store) and return text. Neither writes files, contacts the network, nor
submits anything.

  * company_research — compile tracker data + a research framework for a company.
  * offer_evaluate   — compare an offer (or several) against the user's own stated
                       salary expectations and preferences; factual only, never
                       financial advice or an accept/reject recommendation.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .base import BaseTool


def _clean(value: Any, n: int = 200) -> str:
    return ("" if value is None else str(value)).strip()[:n]


class _ResearchBase(BaseTool):
    def __init__(self, profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory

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


class CompanyResearchTool(_ResearchBase):
    @property
    def name(self) -> str:
        return "company_research"

    @property
    def description(self) -> str:
        return ("Compile a research brief for a company: roles already in your tracker, "
                "observed salary vs your expectation, a research checklist (what to verify "
                "via web search) and questions to ask them. Read-only; does not fetch live "
                "web data or invent facts.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "company": {"type": "string", "description": "Company name to research."},
            },
            "required": ["company"],
        }

    def execute(self, **kwargs) -> Dict[str, Any]:
        company = _clean(kwargs.get("company"), 160)
        if not company:
            return {"content": "Please name a company to research.", "is_error": True}
        try:
            profile = self._profile().get_profile()
        except Exception as exc:
            return {"content": f"Could not read your career profile: {exc}", "is_error": True}

        saved: List[Dict[str, Any]] = []
        try:
            low = company.lower()
            for j in self._jobs().list_jobs(limit=200):
                jc = str(j.get("company") or "").lower()
                if jc and (low in jc or jc in low):
                    saved.append(j)
        except Exception:
            saved = []

        from agent.career_research import build_company_brief, render_company_brief
        brief = build_company_brief(profile, company, saved)
        return {"content": render_company_brief(brief)}


class OfferEvaluateTool(_ResearchBase):
    @property
    def name(self) -> str:
        return "offer_evaluate"

    @property
    def description(self) -> str:
        return ("Compare a job offer against YOUR OWN stated salary expectations and "
                "preferences, and list clarifying/negotiation questions. Accepts one offer "
                "(base, currency, period, bonus, equity_value, benefits_value, location, "
                "company, role) or an 'offers' list to compare several. Read-only; a factual "
                "comparison and checklist only \u2014 not financial advice or an accept/reject "
                "recommendation.")

    @property
    def parameters(self) -> Dict[str, Any]:
        offer_props = {
            "company": {"type": "string"},
            "role": {"type": "string"},
            "base": {"type": "number", "description": "Base salary amount."},
            "currency": {"type": "string", "description": "e.g. AED, EUR, USD."},
            "period": {"type": "string", "description": "year | month (default year)."},
            "bonus": {"type": "number"},
            "equity_value": {"type": "number", "description": "Annualised equity value, if known."},
            "benefits_value": {"type": "number"},
            "location": {"type": "string"},
        }
        return {
            "type": "object",
            "properties": {
                **offer_props,
                "offers": {
                    "type": "array",
                    "description": "Two or more offers to compare (each with the fields above).",
                    "items": {"type": "object", "properties": offer_props},
                },
            },
            "required": [],
        }

    def execute(self, **kwargs) -> Dict[str, Any]:
        try:
            profile = self._profile().get_profile()
        except Exception as exc:
            return {"content": f"Could not read your career profile: {exc}", "is_error": True}

        offers = kwargs.get("offers")
        if isinstance(offers, list) and len(offers) >= 2:
            from agent.career_research import compare_offers, render_comparison
            return {"content": render_comparison(compare_offers(profile, offers))}

        single = offers[0] if isinstance(offers, list) and offers else kwargs
        if single.get("base") in (None, ""):
            return {"content": "Please give at least the base salary (and ideally currency, "
                               "period and location) to evaluate an offer.", "is_error": True}

        from agent.career_research import evaluate_offer, render_offer_evaluation
        return {"content": render_offer_evaluation(evaluate_offer(profile, single))}

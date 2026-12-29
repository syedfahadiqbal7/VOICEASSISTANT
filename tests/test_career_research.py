"""Tests for company_research + offer_evaluate (Career research gap).

Deterministic, honest: no fabricated company facts; offer evaluation compares only
against the user's own expectations and never gives financial advice or an
accept/reject recommendation.
"""
import pytest

from agent.career_profile import CareerProfileStore


def _profile(tmp_path):
    store = CareerProfileStore(tmp_path / "career.json")
    store.update_profile({
        "personal": {"full_name": "Verified Person"},
        "years_experience": 15,
        "preferences": {
            "preferred_locations": ["Dubai", "Abu Dhabi"],
            "willing_to_relocate": True,
            "expected_salary": {"min": 300000, "max": 400000, "currency": "AED", "period": "year"},
            "salary_expectations": [
                {"region": "Germany", "min": 90000, "max": 120000, "currency": "EUR", "period": "year"},
            ],
        },
    })
    return store


# -------------------------------------------------------------- company brief --

def test_company_brief_with_saved_jobs(tmp_path):
    from agent.career_research import build_company_brief, render_company_brief
    jobs = [{"title": "Solution Architect", "company": "Mashreq", "location": "Dubai",
             "salary_text": "AED 25k-40k", "salary_min": 300000, "salary_max": 480000,
             "score": 94, "status": "interested", "url": "https://x"}]
    brief = build_company_brief(_profile(tmp_path).get_profile(), "Mashreq", jobs)
    text = render_company_brief(brief)
    assert "Mashreq" in text
    assert "Solution Architect" in text and "94%" in text
    assert "RESEARCH CHECKLIST" in text and "QUESTIONS TO ASK THEM" in text
    assert "does not fetch live web data" in text.lower()  # honest about scope


def test_company_brief_without_saved_jobs(tmp_path):
    from agent.career_research import build_company_brief, render_company_brief
    text = render_company_brief(build_company_brief(_profile(tmp_path).get_profile(), "Unknown Co", []))
    assert "no saved roles" in text.lower()


def test_company_research_tool_is_readonly(tmp_path):
    from tools.career_research_tools import CompanyResearchTool

    class _Jobs:
        def list_jobs(self, limit=200):
            return [{"company": "Mashreq", "title": "SA", "location": "Dubai", "score": 90, "status": "new"}]

    store = _profile(tmp_path)
    tool = CompanyResearchTool(profile_store_factory=lambda: store, job_store_factory=lambda: _Jobs())
    out = tool.execute(company="Mashreq")
    assert not out.get("is_error") and "Mashreq" in out["content"]


def test_company_research_requires_name(tmp_path):
    from tools.career_research_tools import CompanyResearchTool
    store = _profile(tmp_path)
    out = CompanyResearchTool(profile_store_factory=lambda: store).execute(company="")
    assert out["is_error"] is True


# ----------------------------------------------------------- offer evaluation --

def test_offer_within_below_above(tmp_path):
    from agent.career_research import evaluate_offer
    p = _profile(tmp_path).get_profile()
    assert evaluate_offer(p, {"base": 350000, "currency": "AED", "period": "year"})["verdict"] == "within_expectation"
    assert evaluate_offer(p, {"base": 200000, "currency": "AED", "period": "year"})["verdict"] == "below_expectation"
    assert evaluate_offer(p, {"base": 500000, "currency": "AED", "period": "year"})["verdict"] == "above_expectation"


def test_offer_region_aware_expectation(tmp_path):
    from agent.career_research import evaluate_offer
    p = _profile(tmp_path).get_profile()
    # A Germany offer is compared to the EUR region expectation, not the AED default.
    ev = evaluate_offer(p, {"base": 100000, "currency": "EUR", "period": "year", "location": "Berlin, Germany"})
    assert ev["verdict"] == "within_expectation"
    assert "Germany" in ev["compare_note"]


def test_offer_units_differ_is_flagged(tmp_path):
    from agent.career_research import evaluate_offer
    ev = evaluate_offer(_profile(tmp_path).get_profile(),
                        {"base": 120000, "currency": "USD", "period": "year"})
    assert ev["verdict"] == "units_differ"
    assert any("units differ" in f.lower() for f in ev["flags"])


def test_offer_missing_parts_flagged_not_invented(tmp_path):
    from agent.career_research import evaluate_offer
    ev = evaluate_offer(_profile(tmp_path).get_profile(),
                        {"base": 350000, "currency": "AED", "period": "year"})
    joined = " ".join(ev["flags"]).lower()
    assert "equity value not provided" in joined and "bonus not provided" in joined
    # Total comp excludes what wasn't given (no fabrication).
    assert ev["offer"]["total"] == 350000


def test_offer_location_fit(tmp_path):
    from agent.career_research import evaluate_offer
    p = _profile(tmp_path).get_profile()
    assert "preferred locations" in evaluate_offer(
        p, {"base": 350000, "currency": "AED", "period": "year", "location": "Dubai"})["location_fit"].lower()
    assert "not in your preferred" in evaluate_offer(
        p, {"base": 350000, "currency": "AED", "period": "year", "location": "Mumbai"})["location_fit"].lower()


def test_offer_is_not_financial_advice(tmp_path):
    from agent.career_research import evaluate_offer, render_offer_evaluation
    text = render_offer_evaluation(evaluate_offer(
        _profile(tmp_path).get_profile(), {"base": 350000, "currency": "AED", "period": "year"})).lower()
    assert "not financial" in text and "not an accept/reject recommendation" in text
    assert "you should accept" not in text and "you should reject" not in text


def test_compare_offers_ranks_total(tmp_path):
    from agent.career_research import compare_offers
    p = _profile(tmp_path).get_profile()
    res = compare_offers(p, [
        {"company": "A", "base": 350000, "bonus": 20000, "currency": "AED", "period": "year"},
        {"company": "B", "base": 380000, "currency": "AED", "period": "year"},
    ])
    assert len(res["evaluations"]) == 2
    assert res["strongest_comp"][0] == "B"  # 380k > 370k total


def test_offer_tool_single_and_compare_and_missing(tmp_path):
    from tools.career_research_tools import OfferEvaluateTool
    store = _profile(tmp_path)
    tool = OfferEvaluateTool(profile_store_factory=lambda: store)
    assert "Offer evaluation" in tool.execute(base=350000, currency="AED", period="year")["content"]
    comp = tool.execute(offers=[{"base": 350000, "currency": "AED", "period": "year"},
                                {"base": 380000, "currency": "AED", "period": "year"}])
    assert "Offer comparison" in comp["content"]
    assert tool.execute(currency="AED")["is_error"] is True  # no base


# ----------------------------------------------------------------- routing ----

def test_outcome_routes_research_and_offer():
    from agent.outcome_compiler import OutcomeCompiler
    c = OutcomeCompiler()
    cr = c.compile("do company research for Emirates NBD")["steps"][0]
    assert cr["tool"] == "company_research" and cr["arguments"]["company"] == "Emirates NBD"
    oe = c.compile("evaluate this offer: AED 30000 per month")["steps"][0]
    assert oe["tool"] == "offer_evaluate" and oe["arguments"]["base"] == 30000.0
    assert c.compile("compare these two offers")["steps"][0]["tool"] == "offer_evaluate"
    # Generic research is not hijacked into company_research.
    assert c.compile("research the latest AI trends") is None

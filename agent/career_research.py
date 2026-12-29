"""Deterministic company-research and offer-evaluation builders (Career gap).

Pure functions (stdlib only), shared by the company_research and offer_evaluate
tools. Honesty-first:

  * company_research compiles what the tracker already knows plus a research
    FRAMEWORK (what to verify, questions to ask). It does NOT fetch live web data
    or invent ratings, revenue, headcount or news.
  * offer_evaluate compares an offer against the user's OWN stated salary
    expectations and preferences and lists clarifying questions. It is a factual
    comparison and a checklist — never personalized financial/investment advice,
    and never an accept/reject recommendation.

Nothing here contacts the network or writes files.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

_NOT_PROVIDED = "[not provided]"


def _num(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _txt(value: Any, limit: int = 160) -> str:
    return ("" if value is None else str(value)).strip()[:limit]


def _money(amount: Optional[float], currency: str) -> str:
    if amount is None:
        return _NOT_PROVIDED
    cur = (currency or "").upper()
    whole = f"{int(amount):,}" if float(amount).is_integer() else f"{amount:,.2f}"
    return f"{cur} {whole}".strip()


# ----------------------------------------------------------- company research --

_RESEARCH_CHECKLIST = [
    "Glassdoor / Indeed rating and recent employee reviews",
    "Recent news, funding, layoffs or restructuring (last 12 months)",
    "Company size, offices and the team you'd join",
    "Tech stack and engineering practices for this role",
    "Typical interview process and number of rounds",
    "Compensation bands for this level (Levels.fyi / Glassdoor)",
    "Growth, product direction and financial health",
]

_QUESTIONS_TO_ASK = [
    "What does success look like in the first 6-12 months for this role?",
    "How is the team structured and who would I work with most closely?",
    "What is the biggest technical or business challenge the team faces now?",
    "What does the interview process involve and what is the timeline?",
    "How are growth, reviews and promotions handled?",
    "What is the on-call / delivery cadence like?",
]


def build_company_brief(profile: Mapping[str, Any], company: str,
                        saved_jobs: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    company = _txt(company, 160)
    jobs = list(saved_jobs or [])

    job_rows: List[Dict[str, Any]] = []
    sal_mins: List[float] = []
    sal_maxs: List[float] = []
    best_score: Optional[float] = None
    for j in jobs:
        smin, smax = _num(j.get("salary_min")), _num(j.get("salary_max"))
        if smin is not None:
            sal_mins.append(smin)
        if smax is not None:
            sal_maxs.append(smax)
        sc = _num(j.get("score"))
        if sc is not None and (best_score is None or sc > best_score):
            best_score = sc
        job_rows.append({
            "title": _txt(j.get("title")), "location": _txt(j.get("location")),
            "salary": _txt(j.get("salary_text")) or _NOT_PROVIDED,
            "score": sc, "status": _txt(j.get("status"), 40), "url": _txt(j.get("url"), 300),
        })

    observed = ""
    if sal_mins or sal_maxs:
        lo = min(sal_mins) if sal_mins else None
        hi = max(sal_maxs) if sal_maxs else None
        observed = "-".join(f"{int(v):,}" for v in (lo, hi) if v is not None)

    prefs = profile.get("preferences") or {}
    exp = prefs.get("expected_salary") or {}
    your_exp = ""
    if exp.get("min") or exp.get("max"):
        rng = "-".join(str(int(v)) for v in (_num(exp.get("min")), _num(exp.get("max"))) if v is not None)
        your_exp = f"{_txt(exp.get('currency'), 8)} {rng} per {_txt(exp.get('period'), 12) or 'year'}".strip()

    return {
        "company": company,
        "saved_jobs": job_rows,
        "salary_observed": observed,
        "your_expectation": your_exp,
        "best_match_score": best_score,
        "research_checklist": list(_RESEARCH_CHECKLIST),
        "questions_to_ask": list(_QUESTIONS_TO_ASK),
        "note": ("Compiles what's in your tracker plus a research framework. It does "
                 "not fetch live web data \u2014 use web search for ratings, news and "
                 "comp bands, and never treat anything unverified as fact."),
    }


def render_company_brief(brief: Mapping[str, Any]) -> str:
    out: List[str] = [f"Company research: {brief.get('company') or '(unnamed)'}", ""]

    jobs = brief.get("saved_jobs") or []
    if jobs:
        out.append(f"IN YOUR TRACKER ({len(jobs)} saved role(s))")
        for j in jobs:
            score = f"{j['score']:.0f}%" if isinstance(j.get("score"), (int, float)) else "n/a"
            out.append(f"  \u2022 {j['title'] or '(role)'} \u2014 {j['location'] or 'location n/a'} "
                       f"| {j['salary']} | match {score} | {j['status'] or 'new'}")
        if brief.get("salary_observed"):
            out.append(f"  Observed salary range (from saved roles): {brief['salary_observed']}")
    else:
        out.append("IN YOUR TRACKER: no saved roles for this company yet "
                   "(use job_discover / job_save first).")
    if brief.get("your_expectation"):
        out.append(f"  Your expectation: {brief['your_expectation']}")
    out.append("")

    out.append("RESEARCH CHECKLIST (verify via web search \u2014 not fetched here)")
    for c in brief.get("research_checklist", []):
        out.append(f"  \u2022 {c}")
    out.append("")

    out.append("QUESTIONS TO ASK THEM")
    for q in brief.get("questions_to_ask", []):
        out.append(f"  \u2022 {q}")
    out.append("")
    out.append("NOTE: " + brief.get("note", ""))
    return "\n".join(out)


# -------------------------------------------------------------- offer evaluation


def normalize_offer(raw: Mapping[str, Any]) -> Dict[str, Any]:
    base = _num(raw.get("base")) or _num(raw.get("base_salary")) or _num(raw.get("salary"))
    bonus = _num(raw.get("bonus"))
    equity = _num(raw.get("equity_value")) or _num(raw.get("equity"))
    benefits = _num(raw.get("benefits_value")) or _num(raw.get("benefits"))
    total = sum(v for v in (base, bonus, equity, benefits) if v is not None) if base is not None else None
    return {
        "company": _txt(raw.get("company")),
        "role": _txt(raw.get("role") or raw.get("title")),
        "base": base,
        "bonus": bonus,
        "equity_value": equity,
        "benefits_value": benefits,
        "currency": _txt(raw.get("currency"), 8).upper(),
        "period": _txt(raw.get("period"), 12) or "year",
        "location": _txt(raw.get("location")),
        "total": total,
    }


def _expectation_for(profile: Mapping[str, Any], location: str) -> Optional[Dict[str, Any]]:
    """Region-aware expectation: a salary_expectations entry whose region matches the
    offer location, else the default expected_salary. Returns None if none set."""
    prefs = profile.get("preferences") or {}
    loc = location.lower()
    for entry in (prefs.get("salary_expectations") or []):
        region = _txt(entry.get("region")).lower()
        if region and loc and (region in loc or loc in region):
            if entry.get("min") or entry.get("max"):
                return {"min": _num(entry.get("min")), "max": _num(entry.get("max")),
                        "currency": _txt(entry.get("currency"), 8).upper(),
                        "period": _txt(entry.get("period"), 12) or "year",
                        "region": _txt(entry.get("region"))}
    exp = prefs.get("expected_salary") or {}
    if exp.get("min") or exp.get("max"):
        return {"min": _num(exp.get("min")), "max": _num(exp.get("max")),
                "currency": _txt(exp.get("currency"), 8).upper(),
                "period": _txt(exp.get("period"), 12) or "year", "region": ""}
    return None


_OFFER_QUESTIONS = [
    "Is the base negotiable, and what is the band for this level?",
    "How is the bonus structured (target %, company vs individual, when paid)?",
    "If there is equity: type (RSU/options), total value basis, vesting and cliff?",
    "What benefits are included (insurance, pension, leave, allowances)?",
    "Is relocation or visa sponsorship covered, and what are the terms?",
    "What is the start date, notice expectation and probation period?",
    "When is the first salary review, and how are raises decided?",
]


def evaluate_offer(profile: Mapping[str, Any], offer: Mapping[str, Any]) -> Dict[str, Any]:
    o = normalize_offer(offer)
    flags: List[str] = []
    exp = _expectation_for(profile, o["location"])

    verdict = "no_expectation_set"
    compare_note = ""
    if exp is None:
        flags.append("No salary expectation in your profile \u2014 set one for a comparison.")
    else:
        same_units = (not exp["currency"] or not o["currency"] or exp["currency"] == o["currency"]) \
            and (exp["period"] == o["period"])
        if o["base"] is None:
            flags.append("Base salary not provided \u2014 cannot compare to your expectation.")
            verdict = "base_missing"
        elif not same_units:
            verdict = "units_differ"
            flags.append(f"Units differ (offer {o['currency'] or '?'}/{o['period']} vs expectation "
                         f"{exp['currency'] or '?'}/{exp['period']}) \u2014 compare manually.")
        else:
            lo, hi = exp["min"], exp["max"]
            if lo is not None and o["base"] < lo:
                verdict = "below_expectation"
            elif hi is not None and o["base"] > hi:
                verdict = "above_expectation"
            else:
                verdict = "within_expectation"
            where = exp.get("region") or "your expectation"
            compare_note = (f"Base {_money(o['base'], o['currency'])} vs {where} "
                            f"{_money(lo, exp['currency'])}\u2013{_money(hi, exp['currency'])} "
                            f"per {exp['period']}.")

    if o["equity_value"] is None:
        flags.append("Equity value not provided \u2014 total comp excludes equity.")
    if o["bonus"] is None:
        flags.append("Bonus not provided \u2014 total comp excludes bonus.")
    if any(o[k] is not None for k in ("bonus", "equity_value", "benefits_value")):
        flags.append(f"Total assumes every part is per {o['period']} \u2014 if bonus or "
                     "equity are annual, compare them separately.")

    prefs = profile.get("preferences") or {}
    locs = [str(l).lower() for l in (prefs.get("preferred_locations") or [])]
    loc_fit = ""
    if o["location"]:
        if any(l in o["location"].lower() or o["location"].lower() in l for l in locs):
            loc_fit = f"{o['location']} is in your preferred locations."
        elif locs:
            relo = "yes" if prefs.get("willing_to_relocate") else "no"
            loc_fit = f"{o['location']} is not in your preferred locations (willing to relocate: {relo})."

    return {
        "offer": o,
        "verdict": verdict,
        "compare_note": compare_note,
        "location_fit": loc_fit,
        "flags": flags,
        "questions": list(_OFFER_QUESTIONS),
        "disclaimer": ("Factual comparison against your own stated expectations and a "
                       "checklist \u2014 not financial or investment advice, and not an "
                       "accept/reject recommendation. The decision is yours."),
    }


_VERDICT_LABEL = {
    "within_expectation": "Base is WITHIN your expected range.",
    "below_expectation": "Base is BELOW your expected range.",
    "above_expectation": "Base is ABOVE your expected range.",
    "units_differ": "Could not compare base (different currency/period).",
    "base_missing": "No base salary given to compare.",
    "no_expectation_set": "No salary expectation set in your profile.",
}


def _render_one(ev: Mapping[str, Any]) -> List[str]:
    o = ev["offer"]
    head = "OFFER"
    if o.get("company"):
        head += f" \u2014 {o['company']}"
    if o.get("role"):
        head += f" ({o['role']})"
    lines = [head]
    lines.append(f"  Base: {_money(o['base'], o['currency'])} per {o['period']}"
                 + (f"  |  Location: {o['location']}" if o.get("location") else ""))
    parts = []
    for label, key in (("Bonus", "bonus"), ("Equity", "equity_value"), ("Benefits", "benefits_value")):
        if o.get(key) is not None:
            parts.append(f"{label} {_money(o[key], o['currency'])}")
    if parts:
        lines.append("  " + "  |  ".join(parts))
    if o.get("total") is not None:
        lines.append(f"  Total comp (numeric parts): {_money(o['total'], o['currency'])} per {o['period']}")
    lines.append(f"  \u2192 {_VERDICT_LABEL.get(ev['verdict'], ev['verdict'])}")
    if ev.get("compare_note"):
        lines.append(f"     {ev['compare_note']}")
    if ev.get("location_fit"):
        lines.append(f"  Location: {ev['location_fit']}")
    if ev.get("flags"):
        lines.append("  Check: " + "; ".join(ev["flags"]))
    return lines


def render_offer_evaluation(ev: Mapping[str, Any]) -> str:
    lines = ["Offer evaluation", ""]
    lines += _render_one(ev)
    lines.append("")
    lines.append("QUESTIONS TO CLARIFY / NEGOTIATE")
    for q in ev.get("questions", []):
        lines.append(f"  \u2022 {q}")
    lines.append("")
    lines.append("NOTE: " + ev.get("disclaimer", ""))
    return "\n".join(lines)


def compare_offers(profile: Mapping[str, Any], offers: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    evals = [evaluate_offer(profile, o) for o in offers]
    best_comp = None
    best_total = None
    for ev in evals:
        t = ev["offer"].get("total")
        cur = ev["offer"].get("currency")
        if t is not None and (best_total is None or t > best_total):
            best_total, best_comp = t, (ev["offer"].get("company") or ev["offer"].get("role") or "this offer", cur, t)
    return {"evaluations": evals, "strongest_comp": best_comp}


def render_comparison(result: Mapping[str, Any]) -> str:
    evals = result.get("evaluations") or []
    lines = [f"Offer comparison ({len(evals)} offers)", ""]
    for ev in evals:
        lines += _render_one(ev)
        lines.append("")
    sc = result.get("strongest_comp")
    if sc:
        lines.append(f"Highest total comp (numeric parts): {sc[0]} \u2014 {_money(sc[2], sc[1])}. "
                     "Comparable only where currency and period match; verify units.")
    lines.append("NOTE: Factual comparison against your own expectations \u2014 not financial "
                 "advice or a recommendation. The decision is yours.")
    return "\n".join(lines)

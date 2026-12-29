"""Deterministic career-intelligence builders (Phase 6, read-only).

Pure functions (stdlib + job_matcher) that turn the encrypted job store and the
Master Career Profile into honest analytics:

  * application funnel    — counts by real job-store status, conversion rates.
  * skills gap            — the skills most often missing across scored roles,
                            computed by re-scoring each job (never invented).
  * pipeline snapshot     — totals, average match, sources, top matches, and the
                            user's own target_job_days (no fabricated timeline).

Nothing here contacts the network, writes files, or gives career/financial advice
beyond surfacing the user's own data.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence

# The job store's real lifecycle. Interview/offer tracking lives in the Excel
# tracker, not here, so the funnel reports only what the store actually knows.
_FUNNEL_ORDER = ("new", "interested", "applied", "rejected", "archived")


def _num(value: Any) -> Optional[float]:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def application_funnel(jobs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    counts = Counter(str(j.get("status") or "new") for j in jobs)
    total = len(jobs)
    ordered = [(s, counts.get(s, 0)) for s in _FUNNEL_ORDER if counts.get(s, 0)]
    for s, c in counts.items():
        if s not in _FUNNEL_ORDER:
            ordered.append((s, c))
    applied = counts.get("applied", 0)
    interested = counts.get("interested", 0)
    return {
        "total": total,
        "by_status": ordered,
        "applied": applied,
        "interested": interested,
        "rejected": counts.get("rejected", 0),
        "applied_rate": round(100 * applied / total) if total else 0,
        "engaged_rate": round(100 * (applied + interested) / total) if total else 0,
    }


def skills_gap(profile: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]],
               top: int = 10) -> Dict[str, Any]:
    try:
        from agent.job_matcher import score_job
    except Exception:
        return {"top_gaps": [], "top_strengths": [], "scored": 0}
    missing: Counter = Counter()
    matched: Counter = Counter()
    scored = 0
    for j in jobs:
        if str(j.get("status")) in ("rejected", "archived"):
            continue
        try:
            res = score_job(profile, j)
        except Exception:
            continue
        scored += 1
        for s in (res.get("missing_skills") or []):
            missing[str(s)] += 1
        for s in (res.get("matched_skills") or []):
            matched[str(s)] += 1
    return {
        "top_gaps": missing.most_common(top),
        "top_strengths": matched.most_common(top),
        "scored": scored,
    }


def pipeline_snapshot(profile: Mapping[str, Any],
                      jobs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    scores = [s for s in (_num(j.get("score")) for j in jobs) if s is not None]
    sources = Counter(str(j.get("source") or "manual") for j in jobs)
    strong = [j for j in jobs if (_num(j.get("score")) or 0) >= 75
              and str(j.get("status")) not in ("rejected", "archived")]
    strong.sort(key=lambda j: _num(j.get("score")) or 0, reverse=True)
    prefs = profile.get("preferences") or {}
    target_days = prefs.get("target_job_days")
    return {
        "total": len(jobs),
        "avg_score": round(sum(scores) / len(scores)) if scores else None,
        "sources": sources.most_common(),
        "strong_matches": [
            {"title": str(j.get("title") or ""), "company": str(j.get("company") or ""),
             "score": _num(j.get("score")), "status": str(j.get("status") or "new")}
            for j in strong[:5]
        ],
        "target_job_days": int(target_days) if isinstance(target_days, (int, float)) and target_days else None,
    }


def build_career_insights(profile: Mapping[str, Any],
                          jobs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    jobs = list(jobs)
    funnel = application_funnel(jobs)
    gaps = skills_gap(profile, jobs)
    snap = pipeline_snapshot(profile, jobs)

    recs: List[str] = []
    if snap["total"] == 0:
        recs.append("No jobs tracked yet \u2014 run job_discover to start building your pipeline.")
    else:
        if funnel["applied"] == 0:
            recs.append("Nothing marked 'applied' yet \u2014 shortlist strong matches and apply.")
        if gaps["top_gaps"]:
            top = ", ".join(s for s, _ in gaps["top_gaps"][:3])
            recs.append(f"Most common skill gaps across your roles: {top}. "
                        "Consider upskilling or re-weighting your target roles.")
        if snap["target_job_days"]:
            recs.append(f"Your target is {snap['target_job_days']} days \u2014 keep a steady "
                        "discover \u2192 apply cadence (the job search runs only while the app is open).")

    return {"funnel": funnel, "gaps": gaps, "snapshot": snap, "recommendations": recs}


def render_career_insights(data: Mapping[str, Any]) -> str:
    f, g, s = data["funnel"], data["gaps"], data["snapshot"]
    out: List[str] = ["Career insights", ""]

    out.append(f"PIPELINE \u2014 {s['total']} role(s) tracked"
               + (f", avg match {s['avg_score']}%" if s.get("avg_score") is not None else ""))
    if s.get("sources"):
        out.append("  Sources: " + ", ".join(f"{src} ({n})" for src, n in s["sources"]))
    if s.get("target_job_days"):
        out.append(f"  Your target: land a role within {s['target_job_days']} days.")
    out.append("")

    out.append("APPLICATION FUNNEL")
    if f["by_status"]:
        for status, n in f["by_status"]:
            out.append(f"  \u2022 {status}: {n}")
        out.append(f"  Engaged (interested+applied): {f['engaged_rate']}%  |  Applied: {f['applied_rate']}%")
    else:
        out.append("  (no roles yet)")
    out.append("")

    out.append(f"SKILLS GAP (across {g['scored']} active role(s))")
    if g["top_gaps"]:
        out.append("  Most-wanted skills you don't list: "
                   + ", ".join(f"{sk} ({c})" for sk, c in g["top_gaps"][:8]))
    else:
        out.append("  No gaps detected (or no active roles to score).")
    if g["top_strengths"]:
        out.append("  Your recurring strengths: "
                   + ", ".join(f"{sk} ({c})" for sk, c in g["top_strengths"][:8]))
    out.append("")

    if s.get("strong_matches"):
        out.append("TOP MATCHES (\u226575%)")
        for m in s["strong_matches"]:
            sc = f"{m['score']:.0f}%" if isinstance(m.get("score"), (int, float)) else "n/a"
            out.append(f"  \u2022 {m['title'] or '(role)'} @ {m['company'] or '?'} \u2014 {sc} ({m['status']})")
        out.append("")

    if data.get("recommendations"):
        out.append("SUGGESTIONS")
        for r in data["recommendations"]:
            out.append(f"  \u2022 {r}")
        out.append("")
    out.append("NOTE: Computed from your tracked jobs and profile only \u2014 no external data.")
    return "\n".join(out)

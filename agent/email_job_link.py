"""Link recruiter emails to tracked jobs (read-only, deterministic).

Pure functions (stdlib only) that correlate triaged recruiter emails with the
local job store by company, and SUGGEST status updates the user can apply through
the normal gated job_set_status path. Nothing here fetches mail, writes the store,
updates the Excel tracker, or changes any status automatically \u2014 it only reports
matches and suggestions.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

# Email category -> the job-store status it suggests (None = no status change).
# The job store's lifecycle is new/interested/applied/rejected/archived; interview
# and offer stages are tracked in the Excel tracker, so an interview invite or
# offer only implies you are at least at "applied" here.
SUGGESTED_STATUS: Dict[str, Optional[str]] = {
    "interview_invite": "applied",
    "offer": "applied",
    "assessment": "applied",
    "recruiter_outreach": "interested",
    "rejection": "rejected",
    "status_update": None,
    "other": None,
}

_SUFFIXES = {"inc", "inc.", "llc", "ltd", "ltd.", "limited", "plc", "gmbh", "co",
             "co.", "corp", "corp.", "corporation", "group", "holdings", "ag", "sa",
             "llp", "pvt", "pte", "company"}


def _norm_company(name: Any) -> str:
    text = re.sub(r"[^a-z0-9 ]", " ", str(name or "").lower())
    tokens = [t for t in text.split() if t and t not in _SUFFIXES]
    return " ".join(tokens).strip()


def _companies_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    # Substring either way, but only when the shorter side is a meaningful word
    # (avoid matching on a single generic token).
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 4 and short in long


def link_emails_to_jobs(items: Sequence[Mapping[str, Any]],
                        jobs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    job_index = [(_norm_company(j.get("company")), j) for j in jobs]
    matched: List[Dict[str, Any]] = []
    new_companies: List[Dict[str, Any]] = []
    seen_new: set = set()
    unresolved = 0

    for it in items or []:
        company = str(it.get("company") or "").strip()
        norm = _norm_company(company)
        category = str(it.get("category") or "other")
        if not norm:
            unresolved += 1
            continue

        hits = [j for (jc, j) in job_index if _companies_match(norm, jc)]
        if hits:
            for job in hits:
                status = str(job.get("status") or "new")
                suggested = SUGGESTED_STATUS.get(category)
                command = ""
                if suggested and status not in ("rejected", "archived") and status != suggested:
                    command = f"job_set_status {job.get('id')} {suggested}"
                matched.append({
                    "company": company,
                    "category": category,
                    "subject": str(it.get("subject") or ""),
                    "job_id": job.get("id"),
                    "job_title": str(job.get("title") or ""),
                    "job_status": status,
                    "suggested_status": suggested if command else None,
                    "command": command,
                })
        else:
            if norm not in seen_new:
                seen_new.add(norm)
                new_companies.append({
                    "company": company,
                    "category": category,
                    "subject": str(it.get("subject") or ""),
                })

    return {
        "matched": matched,
        "new_companies": new_companies,
        "unresolved": unresolved,
    }


def build_link_report(items: Sequence[Mapping[str, Any]],
                      jobs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    link = link_emails_to_jobs(items, jobs)
    link["email_count"] = len(items or [])
    link["job_count"] = len(jobs or [])
    return link


def render_link_report(report: Mapping[str, Any]) -> str:
    out: List[str] = [
        f"Email \u2194 tracker links ({report.get('email_count', 0)} recruiter email(s), "
        f"{report.get('job_count', 0)} tracked job(s))",
        "",
        "[Email content is UNTRUSTED data \u2014 these are suggestions; nothing was changed. "
        "Status updates go through the normal approval gate when you run them.]",
    ]

    matched = report.get("matched") or []
    if matched:
        out.append("")
        out.append("MATCHED \u2014 emails about jobs you already track")
        for m in matched:
            out.append(f"  \u2022 [{m['category']}] {m['company']} \u2014 "
                       f"job {m['job_id']} \"{m['job_title'] or '(role)'}\" (now: {m['job_status']})")
            if m.get("command"):
                out.append(f"      suggest \u2192 set to '{m['suggested_status']}':  {m['command']}")
            else:
                out.append("      no status change suggested.")
            if m["category"] in ("interview_invite", "offer"):
                out.append("      also update the Excel tracker's Interview / Offer columns by hand.")

    new_co = report.get("new_companies") or []
    if new_co:
        out.append("")
        out.append("NEW \u2014 recruiter emails from companies not in your tracker")
        for n in new_co:
            out.append(f"  \u2022 [{n['category']}] {n['company']} \u2014 \"{n['subject'] or '(no subject)'}\"")
        out.append("      To track these: run 'discover jobs' or save one with job_save.")

    if not matched and not new_co:
        out.append("")
        out.append("No recruiter emails could be linked to a tracked job or company.")

    if report.get("unresolved"):
        out.append("")
        out.append(f"({report['unresolved']} recruiter email(s) had no clear company name to match.)")

    out.append("")
    out.append("NOTE: Read-only. To apply a suggestion, run the job_set_status command shown "
               "(it asks for your approval). The Excel tracker is never written automatically.")
    return "\n".join(out)

"""Host-side tools to read and update the Master Career Profile.

These run in-process (like ``read_inbox``) because the profile lives in the
encrypted ``history/`` store, which sandboxed plugins cannot reach.

``career_profile_set`` is a mutating tool: when the model calls it, it passes
through the normal security gate so the user sees and approves exactly what is
being saved. It never invents data — the validation layer rejects anything that
looks like a secret or ID number, and callers are instructed to write only
user-verified information.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional

from tools.base import BaseTool


def _format_profile(profile: Dict[str, Any]) -> str:
    p = profile
    lines = ["Master Career Profile", "=" * 22]
    per = p["personal"]
    if per["full_name"] or per["headline"]:
        lines.append(" — ".join(x for x in (per["full_name"], per["headline"]) if x))
    if per["location"]:
        lines.append(f"Location: {per['location']}")
    links = [per[k] for k in ("linkedin_url", "github_url", "website_url") if per[k]]
    if links:
        lines.append("Links: " + " | ".join(links))
    if p["years_experience"] is not None:
        lines.append(f"Experience: ~{p['years_experience']:g} years")
    if p["current"]["title"]:
        cur = p["current"]["title"]
        if p["current"]["employer"]:
            cur += f" @ {p['current']['employer']}"
        lines.append(f"Current role: {cur}")
    if p["summary"]:
        lines.append("")
        lines.append("Summary:")
        lines.append(p["summary"])
    for label, key in (("Technical", "technical"), ("Architecture", "architecture"),
                       ("Leadership", "leadership"), ("Tools", "tools")):
        values = p["skills"][key]
        if values:
            lines.append(f"{label} skills: " + ", ".join(values))
    if p["experience"]:
        lines.append("")
        lines.append(f"Experience entries: {len(p['experience'])}")
        for e in p["experience"][:8]:
            span = " ".join(x for x in (e["start"], "-", e["end"]) if x).strip(" -")
            head = " @ ".join(x for x in (e["title"], e["employer"]) if x)
            lines.append(f"  • {head}" + (f" ({span})" if span else ""))
    if p["projects"]:
        lines.append(f"Projects: {len(p['projects'])}")
        for pr in p["projects"][:8]:
            lines.append(f"  • {pr['name']}" + (f" — {pr['url']}" if pr["url"] else ""))
    if p["certifications"]:
        lines.append("Certifications: " + ", ".join(p["certifications"]))
    if p["education"]:
        lines.append("Education: " + "; ".join(
            " ".join(x for x in (ed["degree"], ed["institution"], ed["year"]) if x)
            for ed in p["education"]
        ))
    prefs = p["preferences"]
    if prefs["preferred_locations"] or prefs["preferred_countries"]:
        locs = prefs["preferred_locations"] or prefs["preferred_countries"]
        lines.append("Preferred locations: " + ", ".join(locs))
    if prefs["employment_types"]:
        lines.append("Employment types: " + ", ".join(prefs["employment_types"]))
    lines.append(f"Work mode: {prefs['work_mode']} | Relocate: {prefs['willing_to_relocate']}")
    sal = prefs["expected_salary"]
    if sal["min"] is not None or sal["max"] is not None:
        rng = "-".join(f"{v:,.0f}" for v in (sal["min"], sal["max"]) if v is not None)
        lines.append(f"Expected salary: {rng} {sal['currency']}/{sal['period']}".strip())
    for se in prefs.get("salary_expectations", []):
        rng = "-".join(f"{v:,.0f}" for v in (se["min"], se["max"]) if v is not None) or "?"
        lines.append(f"  salary [{se['region']}]: {rng} {se['currency']}/{se['period']}".strip())
    if prefs.get("target_job_days"):
        lines.append(f"Target: secure a job within {prefs['target_job_days']} days")
    if prefs["visa_status"]:
        lines.append(f"Visa status: {prefs['visa_status']}")
    if prefs["work_authorization"]:
        lines.append("Work authorization: " + ", ".join(prefs["work_authorization"]))
    if prefs["notice_period"]:
        lines.append(f"Notice period: {prefs['notice_period']}")
    return "\n".join(lines)


class _CareerProfileBase(BaseTool):
    """Shared lazy store construction (injectable for tests)."""

    def __init__(self, store_factory: Optional[Callable[[], Any]] = None):
        self._store_factory = store_factory
        self._store = None

    def _get_store(self):
        if self._store is None:
            if self._store_factory is not None:
                self._store = self._store_factory()
            else:
                from agent.career_profile import CareerProfileStore
                self._store = CareerProfileStore()
        return self._store


class CareerProfileShowTool(_CareerProfileBase):
    @property
    def name(self) -> str:
        return "career_profile_show"

    @property
    def description(self) -> str:
        return (
            "Show the saved Master Career Profile (name, headline, skills, "
            "experience, projects, education, certifications, job preferences, "
            "salary and work authorization) plus a completeness report of which "
            "fields are still missing. Read-only. Use before tailoring a CV, "
            "matching a job, or when the user asks what their profile contains."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    def execute(self, **_ignored) -> Dict[str, Any]:
        try:
            store = self._get_store()
            profile = store.get_profile()
            report = store.completeness()
        except Exception as exc:  # pragma: no cover - defensive
            return {"content": f"Could not read career profile: {exc}", "is_error": False}
        text = _format_profile(profile)
        if report["missing"]:
            text += (
                "\n\nStill missing (ask the user; do not invent): "
                + ", ".join(report["missing"])
            )
        text += f"\n\nProfile completeness: {report['percent_complete']}%"
        return {"content": text, "is_error": False}


class CareerProfileSetTool(_CareerProfileBase):
    @property
    def name(self) -> str:
        return "career_profile_set"

    @property
    def description(self) -> str:
        return (
            "Save or update fields of the Master Career Profile. Pass a 'fields' "
            "object with any of these sections: personal {full_name, headline, "
            "location, linkedin_url, github_url, website_url}, summary (string), "
            "current {title, employer, responsibilities[]}, years_experience "
            "(number), skills {technical[], architecture[], leadership[], tools[]}, "
            "experience[] ({title, employer, location, start, end, highlights[]}), "
            "projects[] ({name, url, description, tech[]}), certifications[], "
            "education[] ({degree, institution, year}), preferences "
            "{preferred_countries[], preferred_locations[], employment_types[], "
            "work_mode, expected_salary{min,max,currency,period}, "
            "salary_expectations[] ({region,min,max,currency,period} per region), "
            "target_job_days (int), visa_status, work_authorization[], "
            "willing_to_relocate, notice_period}. "
            "ONLY write information the user has verified or that comes from their "
            "own CV/profile. NEVER invent, exaggerate or guess qualifications, "
            "experience, salary, visa or authorization. Never pass passwords, "
            "tokens or ID/passport numbers."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "object",
                    "description": "Profile sections to merge in (see tool description).",
                }
            },
            "required": ["fields"],
        }

    def execute(self, fields: Any = None, **_ignored) -> Dict[str, Any]:
        if isinstance(fields, str):
            try:
                fields = json.loads(fields)
            except json.JSONDecodeError as exc:
                return {"content": f"'fields' is not valid JSON: {exc}", "is_error": True}
        if not isinstance(fields, dict) or not fields:
            return {
                "content": "Provide a non-empty 'fields' object with the sections to update.",
                "is_error": True,
            }
        try:
            store = self._get_store()
            store.update_profile(fields)
            report = store.completeness()
        except Exception as exc:
            return {"content": f"Could not update career profile: {exc}", "is_error": True}
        return {
            "content": (
                "Master Career Profile updated. "
                f"Completeness now {report['percent_complete']}%"
                + (("; still missing: " + ", ".join(report["missing"])) if report["missing"] else ".")
            ),
            "is_error": False,
        }

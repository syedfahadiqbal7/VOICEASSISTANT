"""Deterministic, honest cover-letter and application-prep builders (Phase 3).

Pure functions (stdlib only) shared by the cover_letter and application_prep
tools. They use ONLY facts present in the Master Career Profile and the job — no
invented metrics, availability, salary or legal declarations. Anything the
profile does not contain is surfaced as a clearly marked placeholder for the user
to fill, never fabricated.

Nothing here submits an application or contacts the network.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Tuple

_NEEDS = "[ADD TO YOUR PROFILE]"


def _txt(value: Any, limit: int = 300) -> str:
    return ("" if value is None else str(value)).strip()[:limit]


def _top_skills(profile: Mapping[str, Any], score: Optional[Mapping[str, Any]], n: int = 6,
                *, exclude: str = "") -> List[str]:
    """Concrete skills to name: matched (from the score) first, then the profile's
    own technical/architecture lists. Deduped, and anything that merely restates the
    target role/headline is dropped so the letter names real skills, not the title."""
    ex = exclude.lower().strip()
    out: List[str] = []
    seen = set()
    buckets: List[str] = []
    if score and score.get("matched_skills"):
        buckets.extend(str(s) for s in score["matched_skills"])
    skills = profile.get("skills") or {}
    for key in ("technical", "architecture", "leadership"):
        buckets.extend(str(s) for s in (skills.get(key) or []))
    for s in buckets:
        s = s.strip()
        low = s.lower()
        if not s or low in seen:
            continue
        if ex and (low == ex or low in ex or ex in low):
            continue
        seen.add(low)
        out.append(s)
    return out[:n]


def _years(profile: Mapping[str, Any]) -> str:
    y = profile.get("years_experience")
    if isinstance(y, (int, float)) and y:
        return str(int(y)) if float(y).is_integer() else str(y)
    return ""


def build_cover_letter(profile: Mapping[str, Any], job: Optional[Mapping[str, Any]] = None,
                       score: Optional[Mapping[str, Any]] = None,
                       *, email: str = "", phone: str = "") -> str:
    """Build a tailored, honest cover-letter body (plain text)."""
    personal = profile.get("personal") or {}
    name = _txt(personal.get("full_name"), 120) or "[Your name]"
    headline = _txt(personal.get("headline"), 160) or _txt((profile.get("current") or {}).get("title"), 160) or "professional"
    role = _txt((job or {}).get("title"), 160)
    company = _txt((job or {}).get("company"), 160)
    years = _years(profile)
    skills = _top_skills(profile, score, exclude=f"{role} {headline}")
    skills_phrase = ", ".join(skills[:4]) if skills else "my core areas"

    # Header
    contact_bits = [b for b in (_txt(personal.get("location"), 120), email.strip(), phone.strip(),
                                _txt(personal.get("linkedin_url"), 200)) if b]
    lines: List[str] = [name]
    if contact_bits:
        lines.append(" | ".join(contact_bits))
    lines.append("")
    lines.append(date.today().strftime("%d %B %Y"))
    lines.append("")

    greeting = f"Dear {company} Hiring Team," if company else "Dear Hiring Manager,"
    lines.append(greeting)
    lines.append("")

    role_at = (f"the {role} position" if role else "this position") + (f" at {company}" if company else "")
    exp_phrase = (f"a {headline} with {years} years of experience" if years
                  else f"a {headline}")
    lines.append(
        f"I am writing to express my interest in {role_at}. As {exp_phrase}, "
        f"I believe my background in {skills_phrase} aligns closely with your needs."
    )
    lines.append("")

    # One or two REAL highlights from experience / projects (never invented).
    highlights: List[str] = []
    for exp in (profile.get("experience") or [])[:2]:
        for hl in (exp.get("highlights") or [])[:1]:
            hl = _txt(hl, 300)
            if hl:
                highlights.append(hl)
    if not highlights:
        for proj in (profile.get("projects") or [])[:1]:
            desc = _txt(proj.get("description"), 300)
            if desc:
                highlights.append(desc)
    if highlights:
        body = "In my recent work, " + " ".join(
            (h if h.endswith(".") else h + ".") for h in highlights[:2]
        )
        lines.append(body)
        lines.append("")

    if skills:
        lines.append(
            "My experience with " + ", ".join(skills[:5])
            + (f" maps directly to the {role} role." if role else " would let me contribute quickly.")
        )
        lines.append("")

    lines.append(
        f"I would welcome the opportunity to discuss how I can contribute"
        + (f" to {company}" if company else "") + ". Thank you for your consideration."
    )
    lines.append("")
    lines.append("Sincerely,")
    lines.append(name)
    return "\n".join(lines)


def build_application_answers(profile: Mapping[str, Any]) -> List[Tuple[str, str, bool]]:
    """Common application questions answered ONLY from the profile.

    Returns (question, answer, filled). Missing values are marked, never invented
    — especially salary, notice period, visa and work authorization.
    """
    prefs = profile.get("preferences") or {}
    out: List[Tuple[str, str, bool]] = []

    years = _years(profile)
    out.append(("Total years of experience", years or _NEEDS, bool(years)))

    sal = prefs.get("expected_salary") or {}
    if sal.get("min") or sal.get("max"):
        cur = _txt(sal.get("currency"), 8)
        per = _txt(sal.get("period"), 12) or "year"
        rng = "-".join(str(v) for v in (sal.get("min"), sal.get("max")) if v)
        out.append(("Expected salary", f"{cur} {rng} per {per}".strip(), True))
    else:
        out.append(("Expected salary", _NEEDS, False))

    notice = _txt(prefs.get("notice_period"), 60)
    out.append(("Notice period", notice or _NEEDS, bool(notice)))

    visa = _txt(prefs.get("visa_status"), 80)
    out.append(("Visa status", visa or _NEEDS, bool(visa)))

    auth = prefs.get("work_authorization") or []
    out.append(("Work authorization", ", ".join(str(a) for a in auth) if auth else _NEEDS, bool(auth)))

    relocate = prefs.get("willing_to_relocate")
    out.append(("Willing to relocate", "Yes" if relocate else "No", True))

    locs = prefs.get("preferred_locations") or []
    out.append(("Preferred locations", ", ".join(str(l) for l in locs) if locs else _NEEDS, bool(locs)))

    mode = _txt(prefs.get("work_mode"), 40)
    out.append(("Work mode", mode if mode and mode != "any" else _NEEDS, bool(mode and mode != "any")))
    return out


def build_application_pack(profile: Mapping[str, Any], job: Optional[Mapping[str, Any]] = None,
                          score: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Assemble an application prep pack (deterministic). Never submits anything."""
    role = _txt((job or {}).get("title"), 160)
    company = _txt((job or {}).get("company"), 160)
    answers = build_application_answers(profile)
    missing = [q for (q, _a, filled) in answers if not filled]
    cover = build_cover_letter(profile, job, score)

    match_summary = ""
    if score and isinstance(score.get("score"), (int, float)):
        match_summary = f"{score['score']:.0f}% match"
        if score.get("missing_skills"):
            match_summary += " — gaps: " + ", ".join(str(g) for g in score["missing_skills"][:5])

    return {
        "role": role,
        "company": company,
        "match_summary": match_summary,
        "cv_recommendation": "Use cv_generate to produce an ATS CV tailored to this role.",
        "cover_letter": cover,
        "answers": answers,
        "missing": missing,
        "checklist": [
            "Generate / tailor your CV (cv_generate).",
            "Review and personalise the cover letter below (cover_letter writes .docx/.pdf).",
            "Fill any [ADD TO YOUR PROFILE] answers with real, truthful values.",
            "Apply on the employer's portal yourself (this assistant never auto-submits).",
            "After applying, mark the job 'applied' (job_set_status) to track it.",
        ],
        "honesty_note": ("Never submit invented salary, notice period, visa or legal "
                         "declarations. Anything marked [ADD TO YOUR PROFILE] must be "
                         "filled by you with a truthful value before you apply."),
    }


def render_application_pack(pack: Mapping[str, Any]) -> str:
    lines: List[str] = []
    head = "Application prep"
    if pack.get("role"):
        head += f": {pack['role']}"
        if pack.get("company"):
            head += f" @ {pack['company']}"
    lines.append(head)
    if pack.get("match_summary"):
        lines.append(pack["match_summary"])
    lines.append("")

    lines.append("CHECKLIST")
    for c in pack.get("checklist", []):
        lines.append(f"  \u2022 {c}")
    lines.append("")

    lines.append("APPLICATION ANSWERS (from your profile \u2014 fill any marked [ADD TO YOUR PROFILE])")
    for q, a, _filled in pack.get("answers", []):
        lines.append(f"  \u2022 {q}: {a}")
    if pack.get("missing"):
        lines.append("")
        lines.append("NEEDS YOUR INPUT before applying: " + ", ".join(pack["missing"]))
    lines.append("")

    lines.append("COVER LETTER DRAFT (review before using)")
    lines.append(pack.get("cover_letter", ""))
    lines.append("")
    lines.append("NOTE: " + pack.get("honesty_note", ""))
    return "\n".join(lines)

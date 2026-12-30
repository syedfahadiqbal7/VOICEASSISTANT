"""Deterministic, explainable job <-> profile matching for Career Phase 2.

Scores a single job posting (title, description, location, salary) against the
saved Master Career Profile and returns a 0-100 fit score plus the concrete
reasons behind it: which of the user's real skills the posting mentions, which
role keywords the posting emphasises that the user does NOT have (honest gaps,
never added to the profile), and seniority / location / salary fit.

Design rules:
  * Pure function, no network, no I/O — fully testable and reproducible.
  * Honest: ``matched_skills`` are only skills the user actually has; gaps are
    only keywords that truly appear in the posting. Nothing is invented.
  * Components with no data (e.g. a posting with no salary) are excluded from
    the denominator, so missing information neither helps nor unfairly hurts.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

try:
    from tools.cv_audit import ROLE_KEYWORDS
except Exception:  # pragma: no cover - keep importable even if audit changes
    ROLE_KEYWORDS = {}

# Component weights (relative; only applicable components count toward the total).
_W_SKILLS = 45
_W_TITLE = 22
_W_SENIORITY = 10
_W_LOCATION = 13
_W_SALARY = 10

_SENIORITY_RANK = {
    "intern": 0, "graduate": 0, "junior": 1, "entry": 1, "associate": 1,
    "mid": 2, "intermediate": 2,
    "senior": 3, "sr": 3,
    "lead": 4, "principal": 4, "staff": 4,
    "manager": 4, "head": 5, "director": 5, "vp": 5, "chief": 5, "architect": 4,
}
_SENIORITY_PATTERNS = [
    (re.compile(r"\b(intern|internship)\b"), "intern"),
    (re.compile(r"\b(graduate|entry[- ]level|junior|jr)\b"), "junior"),
    (re.compile(r"\b(associate)\b"), "associate"),
    (re.compile(r"\b(mid[- ]level|intermediate)\b"), "mid"),
    (re.compile(r"\b(senior|sr)\b"), "senior"),
    (re.compile(r"\b(principal|staff)\b"), "principal"),
    (re.compile(r"\b(lead)\b"), "lead"),
    (re.compile(r"\b(head of|director|vp|vice president|chief)\b"), "director"),
    (re.compile(r"\b(manager)\b"), "manager"),
]
_REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|anywhere)\b", re.IGNORECASE)
_STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "of", "in", "to", "with", "on", "at",
    "senior", "junior", "lead", "principal", "staff", "mid", "level",
    "engineer", "developer", "specialist", "role", "job", "position", "m", "f",
}


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _tokens(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9#.+]+", (text or "").lower()) if t not in _STOPWORDS]


def _all_profile_skills(profile: Dict[str, Any]) -> List[str]:
    skills = profile.get("skills") or {}
    out: List[str] = []
    seen = set()
    for key in ("technical", "architecture", "leadership", "tools"):
        for s in (skills.get(key) or []):
            k = s.casefold()
            if k not in seen:
                seen.add(k)
                out.append(s)
    return out


def _profile_corpus(profile: Dict[str, Any]) -> str:
    """Lowercased text of everything the user demonstrably has.

    Expertise lives in the headline, summary and experience bullets, not only in
    the ``skills`` arrays — so gap detection and domain-fit must consult all of
    it, or core strengths get wrongly flagged as missing.
    """
    parts: List[str] = list(_all_profile_skills(profile))
    personal = profile.get("personal") or {}
    parts.append(personal.get("headline", ""))
    parts.append(profile.get("summary", ""))
    current = profile.get("current") or {}
    parts.append(current.get("title", ""))
    parts.extend(current.get("responsibilities") or [])
    for e in (profile.get("experience") or []):
        parts.append(e.get("title", ""))
        parts.append(e.get("employer", ""))
        parts.extend(e.get("highlights") or [])
    parts.extend(profile.get("certifications") or [])
    for pr in (profile.get("projects") or []):
        parts.append(pr.get("name", ""))
        parts.append(pr.get("description", ""))
        parts.extend(pr.get("tech") or [])
    return " \n ".join(p for p in parts if p).lower()


def _jd_role_keywords(jd_low: str) -> List[str]:
    """Domain role keywords (from the packs) the posting actually mentions."""
    out: List[str] = []
    seen = set()
    for pack, kws in ROLE_KEYWORDS.items():
        if pack == "ats_general":
            continue
        for kw in kws:
            k = kw.lower()
            if k in jd_low and k not in seen:
                seen.add(k)
                out.append(kw)
    return out


def _detect_seniority(text_low: str) -> Optional[str]:
    for pattern, label in _SENIORITY_PATTERNS:
        if pattern.search(text_low):
            return label
    return None


def _score_skills(profile_skills: List[str], corpus: str,
                  jd_low: str) -> Tuple[Optional[float], str, List[str]]:
    if not profile_skills and not corpus.strip():
        return None, "No profile data to match against.", []

    # Named skills the posting mentions (strongest, most literal signal).
    named = [s for s in profile_skills if s.lower() in jd_low]
    matched_display: List[str] = list(named)
    named_low = {m.lower() for m in matched_display}

    jd_keywords = _jd_role_keywords(jd_low)
    if jd_keywords:
        # How much of what THIS posting demands can the user demonstrate anywhere
        # in their profile (not just the skills arrays)?
        covered = [k for k in jd_keywords if k.lower() in corpus]
        for k in covered:
            if k.lower() not in named_low:
                matched_display.append(k)
                named_low.add(k.lower())
        frac_kw = len(covered) / len(jd_keywords)
        expected = min(max(len(profile_skills), 1), 10)
        frac_named = min(1.0, len(named) / expected) if profile_skills else 0.0
        fraction = max(frac_kw, frac_named)
        reason = (
            f"You cover {len(covered)}/{len(jd_keywords)} of the posting's key skills"
            + (f": {', '.join(covered[:10])}" if covered else "")
        )
        return fraction, reason, matched_display

    if not profile_skills:
        return None, "No named skills saved to match this posting.", matched_display
    expected = min(max(len(profile_skills), 1), 10)
    fraction = min(1.0, len(named) / expected)
    reason = (
        f"{len(named)} of your skills appear in this posting"
        + (f": {', '.join(named[:10])}" if named else "")
    )
    return fraction, reason, matched_display


def _score_title(profile: Dict[str, Any], job_title: str) -> Tuple[Optional[float], str]:
    job_title = _norm(job_title)
    if not job_title:
        return None, ""
    role_sources = [
        profile["personal"].get("headline", ""),
        profile["current"].get("title", ""),
    ]
    role_tokens = set()
    for src in role_sources:
        role_tokens.update(_tokens(src))
    if not role_tokens:
        return None, "No headline/current title in your profile to match the job title."
    jt = set(_tokens(job_title))
    if not jt:
        return None, ""
    overlap = jt & role_tokens
    fraction = len(overlap) / len(jt)
    if overlap:
        reason = f"Job title overlaps your profile on: {', '.join(sorted(overlap))}."
    else:
        reason = f"Job title '{job_title}' does not match your profile titles."
    return min(1.0, fraction), reason


def _score_seniority(profile: Dict[str, Any], jd_low: str) -> Tuple[Optional[float], str, Optional[str]]:
    level = _detect_seniority(jd_low)
    if level is None:
        return None, "", None
    years = profile.get("years_experience")
    if years is None:
        return None, "", None
    wanted = _SENIORITY_RANK.get(level, 2)
    # Approximate the user's own level from years of experience.
    if years < 2:
        user = 1
    elif years < 5:
        user = 2
    elif years < 9:
        user = 3
    else:
        user = 4
    if user >= wanted:
        if user - wanted >= 2:
            return 0.6, f"You may be over-qualified for a {level} role (~{years:g}y experience).", \
                f"Possibly over-qualified for a {level} role."
        return 1.0, f"Your ~{years:g}y experience fits a {level}-level role.", None
    gap = wanted - user
    return max(0.0, 1 - 0.35 * gap), \
        f"This {level}-level role may expect more seniority than ~{years:g}y.", \
        f"Role targets {level} level; you have ~{years:g}y."


def _score_location(profile: Dict[str, Any], job_location: str, jd_low: str) \
        -> Tuple[Optional[float], str, Optional[str]]:
    prefs = profile.get("preferences") or {}
    wanted = [x.lower() for x in (prefs.get("preferred_locations") or [])]
    wanted += [x.lower() for x in (prefs.get("preferred_countries") or [])]
    work_mode = prefs.get("work_mode", "any")
    loc_low = (job_location or "").lower()
    is_remote = bool(_REMOTE_RE.search(job_location or "") or _REMOTE_RE.search(jd_low))

    if is_remote and work_mode in ("any", "remote_only", "hybrid"):
        return 1.0, "Role is remote-friendly, which fits your work mode.", None
    if not loc_low:
        return None, "", None
    if not wanted:
        return None, "No preferred locations saved to compare the job location.", None
    for w in wanted:
        if w and (w in loc_low or loc_low in w):
            return 1.0, f"Location '{_norm(job_location)}' matches your preferences.", None
    if prefs.get("willing_to_relocate"):
        return 0.6, f"Location '{_norm(job_location)}' is outside your preferences, " \
                    "but you are open to relocating.", None
    return 0.2, f"Location '{_norm(job_location)}' is outside your preferred locations.", \
        f"Location '{_norm(job_location)}' not in your preferences."


def _score_salary(profile: Dict[str, Any], job: Dict[str, Any]) \
        -> Tuple[Optional[float], str, Optional[str]]:
    jmin = job.get("salary_min")
    jmax = job.get("salary_max")
    if not isinstance(jmin, (int, float)) and not isinstance(jmax, (int, float)):
        return None, "", None
    prefs = profile.get("preferences") or {}
    expected = prefs.get("expected_salary") or {}
    want_min = expected.get("min")
    # Prefer a region-specific expectation if the job location names that region.
    job_loc = (job.get("location") or "").lower()
    for se in (prefs.get("salary_expectations") or []):
        region = (se.get("region") or "").lower()
        if region and region in job_loc and se.get("min") is not None:
            want_min = se["min"]
            break
    if want_min is None:
        return None, "No salary expectation saved to compare.", None
    offer = jmax if isinstance(jmax, (int, float)) else jmin
    if offer is None:
        return None, "", None
    if offer >= want_min:
        return 1.0, f"Posted salary ({offer:,.0f}) meets your expectation ({want_min:,.0f}).", None
    ratio = offer / want_min if want_min else 0
    return max(0.0, ratio), \
        f"Posted salary ({offer:,.0f}) is below your expectation ({want_min:,.0f}).", \
        f"Salary below expectation ({offer:,.0f} < {want_min:,.0f})."


def _gap_keywords(corpus: str, jd_low: str) -> List[str]:
    """Role keywords the posting emphasises that are nowhere in the profile.

    Checks the whole profile corpus (headline, summary, experience, skills), so a
    strength expressed only in the narrative is not wrongly reported as a gap.
    """
    gaps: List[str] = []
    for kw in _jd_role_keywords(jd_low):
        if kw.lower() not in corpus:
            gaps.append(kw)
    return gaps


def score_job(profile: Dict[str, Any], job: Dict[str, Any]) -> Dict[str, Any]:
    """Score a single ``job`` against ``profile``.

    Returns ``{score, matched_skills, missing_skills, fit_reasons, concerns}``.
    ``score`` is 0-100, rounded to one decimal; it is ``0.0`` only when there is
    genuinely nothing to go on.
    """
    profile = profile or {}
    profile.setdefault("personal", {})
    profile.setdefault("current", {})

    title = _norm(job.get("title"))
    description = _norm(job.get("description"))
    location = _norm(job.get("location"))
    jd_text = f"{title}\n{description}".strip()
    jd_low = jd_text.lower()

    profile_skills = _all_profile_skills(profile)
    corpus = _profile_corpus(profile)

    components: List[Tuple[int, Optional[float]]] = []
    reasons: List[str] = []
    concerns: List[str] = []

    sk_frac, sk_reason, matched = _score_skills(profile_skills, corpus, jd_low)
    components.append((_W_SKILLS, sk_frac))
    if sk_reason:
        reasons.append(sk_reason)

    ti_frac, ti_reason = _score_title(profile, title)
    components.append((_W_TITLE, ti_frac))
    if ti_reason:
        reasons.append(ti_reason)

    se_frac, se_reason, se_concern = _score_seniority(profile, jd_low)
    components.append((_W_SENIORITY, se_frac))
    if se_reason:
        reasons.append(se_reason)
    if se_concern:
        concerns.append(se_concern)

    lo_frac, lo_reason, lo_concern = _score_location(profile, location, jd_low)
    components.append((_W_LOCATION, lo_frac))
    if lo_reason:
        reasons.append(lo_reason)
    if lo_concern:
        concerns.append(lo_concern)

    sa_frac, sa_reason, sa_concern = _score_salary(profile, job)
    components.append((_W_SALARY, sa_frac))
    if sa_reason:
        reasons.append(sa_reason)
    if sa_concern:
        concerns.append(sa_concern)

    total_weight = sum(w for w, frac in components if frac is not None)
    if total_weight <= 0:
        score = 0.0
    else:
        earned = sum(w * frac for w, frac in components if frac is not None)
        score = round(100 * earned / total_weight, 1)

    missing = _gap_keywords(corpus, jd_low)
    if missing:
        concerns.append("Posting emphasises keywords not in your profile: "
                        + ", ".join(missing[:10]))

    return {
        "score": score,
        "matched_skills": matched,
        "missing_skills": missing,
        "fit_reasons": reasons,
        "concerns": concerns,
    }

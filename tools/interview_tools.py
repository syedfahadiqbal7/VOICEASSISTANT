"""Host-side, read-only interview preparation (Career Phase 3).

``interview_prep`` turns the encrypted Master Career Profile (and, optionally, a
saved or pasted job) into a structured prep pack: likely questions tailored to
the detected role, talking points drawn from the candidate's REAL experience and
projects, honest gaps to prepare for, smart questions to ask, and a company-
research checklist.

It is deterministic and never invents experience: talking points come only from
what the profile actually contains, and gaps are stated plainly rather than
papered over. Nothing here contacts the network or sends anything.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from tools.base import BaseTool

try:
    from tools.cv_audit import ROLE_KEYWORDS
except Exception:  # pragma: no cover - cv_audit always present in app
    ROLE_KEYWORDS = {}


_BEHAVIORAL = [
    "Tell me about yourself and your career so far.",
    "Why this role, and why this company, right now?",
    "Walk me through a project you're most proud of and your specific contribution.",
    "Tell me about a time you disagreed with a stakeholder and how you resolved it.",
    "Describe a setback or failure and what you changed afterwards.",
    "How do you prioritise when several things are urgent at once?",
]

_ARCHITECTURE = [
    "Walk me through the architecture of a system you designed end to end.",
    "How do you weigh technical debt against delivery deadlines?",
    "How do you approach a build-vs-buy or technology-selection decision?",
    "How do you design for scalability, availability and security (non-functionals)?",
    "How do you document and communicate architecture to non-technical stakeholders?",
]

_LEADERSHIP = [
    "How do you grow and mentor engineers on your team?",
    "Tell me about a time you turned around an under-performing project or team.",
    "How do you align a team around a technical direction people disagree on?",
]

# Role-specific question banks keyed by the cv_audit ROLE_KEYWORDS packs.
_ROLE_QUESTIONS: Dict[str, List[str]] = {
    "solution_architect_net": [
        "How do you decide between a monolith and microservices for a new system?",
        "How do you design and version REST APIs for multiple consumers?",
        "How do you handle distributed transactions / eventual consistency?",
        "Describe your CI/CD pipeline and deployment strategy on Azure.",
        "How do you approach observability and troubleshooting in a distributed system?",
    ],
    "banking_payments": [
        "Walk me through an EMV / card-present transaction flow.",
        "How do you keep a system PCI-DSS compliant in practice?",
        "Explain ISO 8583 messaging and where you've used it.",
        "How do you design tokenization and key management (HSM) for card data?",
        "How do you handle clearing, settlement and chargeback flows?",
    ],
}

_ASK_THEM = [
    "What does success in this role look like in the first 6\u201312 months?",
    "What are the biggest technical or organisational challenges the team faces now?",
    "How is the team structured, and who would I work with most closely?",
    "What does the delivery / release process look like day to day?",
    "What are the next steps in your process, and your timeline?",
]


def _corpus(profile: Dict[str, Any], job: Optional[Dict[str, Any]]) -> str:
    parts: List[str] = []
    personal = profile.get("personal") or {}
    parts.append(str(personal.get("headline", "")))
    parts.append(str(profile.get("summary", "")))
    current = profile.get("current") or {}
    parts.append(str(current.get("title", "")))
    skills = profile.get("skills") or {}
    for key in ("technical", "architecture", "leadership", "tools"):
        parts.extend(skills.get(key) or [])
    for exp in profile.get("experience") or []:
        parts.append(str(exp.get("title", "")))
        parts.extend(exp.get("highlights") or [])
    if job:
        parts.append(str(job.get("title", "")))
        parts.append(str(job.get("description", "")))
    return " \n ".join(p for p in parts if p).lower()


def _detect_packs(corpus: str) -> List[str]:
    packs: List[str] = []
    for pack, kws in ROLE_KEYWORDS.items():
        if pack == "ats_general":
            continue
        hits = sum(1 for kw in kws if kw.lower() in corpus)
        if hits >= 3:
            packs.append(pack)
    return packs


def _talking_points(profile: Dict[str, Any]) -> List[str]:
    points: List[str] = []
    for exp in (profile.get("experience") or [])[:4]:
        title = str(exp.get("title", "")).strip()
        employer = str(exp.get("employer", "")).strip()
        head = " at ".join(p for p in (title, employer) if p)
        for hl in (exp.get("highlights") or [])[:2]:
            hl = str(hl).strip()
            if hl:
                prefix = f"[{head}] " if head else ""
                points.append(f"{prefix}{hl}")
    for proj in (profile.get("projects") or [])[:3]:
        name = str(proj.get("name", "")).strip()
        desc = str(proj.get("description", "")).strip()
        if name:
            points.append(f"[Project: {name}] {desc}".strip())
    return points


def build_interview_prep(profile: Dict[str, Any],
                         job: Optional[Dict[str, Any]] = None,
                         score: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build a structured, honest interview prep pack. Pure / deterministic."""
    corpus = _corpus(profile, job)
    packs = _detect_packs(corpus)

    questions: List[str] = list(_BEHAVIORAL)
    skills = profile.get("skills") or {}
    if skills.get("architecture") or "architect" in corpus:
        questions += _ARCHITECTURE
    if skills.get("leadership") or "lead" in corpus or "mentor" in corpus:
        questions += _LEADERSHIP
    for pack in packs:
        questions += _ROLE_QUESTIONS.get(pack, [])

    # Honest gaps: prefer a real match score's missing skills when a job is given.
    gaps: List[str] = []
    if score and isinstance(score.get("missing_skills"), list):
        gaps = [str(g) for g in score["missing_skills"] if g]

    company = ""
    if job:
        company = str(job.get("company", "")).strip()

    return {
        "role": (str(job.get("title", "")).strip() if job else ""),
        "company": company,
        "detected_focus": packs,
        "questions": questions,
        "talking_points": _talking_points(profile),
        "gaps": gaps,
        "questions_to_ask": list(_ASK_THEM),
        "company_checklist": [
            "Recent news, products and strategy.",
            "Who the interviewers are (LinkedIn) and their background.",
            "The team's tech stack and how your experience maps to it.",
            "Competitors and where this company sits in the market.",
        ] if company else [],
        "has_profile": bool(_talking_points(profile)),
    }


def render_interview_prep(prep: Dict[str, Any]) -> str:
    lines: List[str] = []
    header = "Interview prep"
    if prep.get("role"):
        header += f": {prep['role']}"
        if prep.get("company"):
            header += f" @ {prep['company']}"
    lines.append(header)
    if prep.get("detected_focus"):
        lines.append("Focus areas detected: " + ", ".join(prep["detected_focus"]))
    lines.append("")

    lines.append("LIKELY QUESTIONS")
    for q in prep.get("questions", []):
        lines.append(f"  \u2022 {q}")
    lines.append("")

    points = prep.get("talking_points") or []
    lines.append("YOUR TALKING POINTS (from your profile \u2014 turn each into a STAR story)")
    if points:
        for p in points:
            lines.append(f"  \u2022 {p}")
    else:
        lines.append("  (Add experience and projects to your career profile for tailored points.)")
    lines.append("")

    gaps = prep.get("gaps") or []
    if gaps:
        lines.append("GAPS TO PREPARE FOR (be honest; show how you'd close them)")
        for g in gaps:
            lines.append(f"  \u2022 {g}")
        lines.append("")

    lines.append("QUESTIONS TO ASK THEM")
    for q in prep.get("questions_to_ask", []):
        lines.append(f"  \u2022 {q}")

    if prep.get("company_checklist"):
        lines.append("")
        lines.append("COMPANY RESEARCH CHECKLIST")
        for c in prep["company_checklist"]:
            lines.append(f"  \u2022 {c}")
    return "\n".join(lines)


class InterviewPrepTool(BaseTool):
    """Read-only: build an interview prep pack from the profile (+ optional job)."""

    def __init__(self, profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory

    @property
    def name(self) -> str:
        return "interview_prep"

    @property
    def description(self) -> str:
        return ("Build a tailored interview preparation pack from your Master Career "
                "Profile: likely questions, talking points from your real experience, "
                "honest gaps, questions to ask, and a company-research checklist. "
                "Optionally focus on a saved job (job_id) or a pasted role. Read-only.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "A saved job's id to prep for (optional)."},
                "title": {"type": "string", "description": "Role title, if not using a saved job."},
                "company": {"type": "string", "description": "Company name (optional)."},
                "description": {"type": "string", "description": "Pasted job description (optional)."},
            },
            "required": [],
        }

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

        job: Optional[Dict[str, Any]] = None
        score: Optional[Dict[str, Any]] = None
        job_id = (kwargs.get("job_id") or "").strip()
        if job_id:
            try:
                saved = self._jobs().get(job_id)
            except Exception:
                saved = None
            if not saved:
                return {"content": f"No saved job with id {job_id}. Use job_list to see ids.",
                        "is_error": True}
            job = saved
        elif (kwargs.get("title") or kwargs.get("description")):
            job = {
                "title": (kwargs.get("title") or "").strip(),
                "company": (kwargs.get("company") or "").strip(),
                "description": (kwargs.get("description") or "").strip(),
            }

        if job:
            try:
                from agent.job_matcher import score_job
                score = score_job(profile, job)
            except Exception:
                score = None

        prep = build_interview_prep(profile, job, score)
        if not prep["has_profile"] and not (job and job.get("description")):
            return {"content": ("Your career profile has no experience or projects yet, so prep "
                                "would be generic. Add them with career_profile_set first."),
                    "is_error": True}
        return {"content": render_interview_prep(prep)}

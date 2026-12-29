"""Host-side CV audit tool (Career Phase 1 / Phase A).

Reads a local CV (.docx / .pdf / .txt / .md), extracts its text and structure,
and returns a concrete, honest audit: ATS keyword coverage (against target-role
packs AND the user's own saved skills), structural gaps, quantification and
weak-language signals, and senior-level readiness checks.

It never rewrites the CV or invents content — it reports what is present and what
is missing so the user (and a later CV-generation step) can improve it with real
information only.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from tools.base import BaseTool

# Self-contained keyword packs (NOT imported from the sandboxed forjob_ats
# plugin — plugin code must never be imported into the host process).
ROLE_KEYWORDS: Dict[str, List[str]] = {
    "solution_architect_net": [
        "solution architect", "software architect", "technical architect",
        ".net", "c#", "asp.net core", "microservices", "distributed systems",
        "api design", "system integration", "architecture documentation",
        "stakeholder", "technical leadership", "azure", "sql server",
        "rest", "soap", "ci/cd", "docker",
    ],
    "banking_payments": [
        "banking", "payments", "card issuance", "card personalization",
        "emv", "hsm", "pci", "iso 8583", "clearing", "settlement",
        "chargeback", "tokenization", "3ds", "pos",
        "acquiring", "issuing", "payment gateway",
    ],
    "ats_general": [
        "led", "designed", "implemented", "delivered", "improved",
        "reduced", "increased", "managed", "integrated", "architected",
    ],
}

_STRONG_VERBS = {
    "led", "designed", "implemented", "delivered", "improved", "reduced",
    "increased", "managed", "integrated", "architected", "built", "launched",
    "migrated", "optimized", "optimised", "automated", "scaled", "mentored",
    "owned", "drove", "spearheaded", "established",
}
_WEAK_PHRASES = [
    "responsible for", "worked on", "helped with", "involved in",
    "duties included", "tasked with", "assisted in",
]
_SECTION_HINTS = {
    "summary": ("summary", "profile", "objective", "about"),
    "experience": ("experience", "employment", "work history", "professional experience"),
    "skills": ("skills", "technical skills", "technologies", "tech stack", "competencies"),
    "education": ("education", "academic", "qualifications"),
    "projects": ("projects", "selected projects", "portfolio"),
    "certifications": ("certification", "certifications", "licenses"),
}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")
_QUANT = re.compile(r"\d+%|\$\s?\d|\b\d{2,}\b|\d+\+")
_FIRST_PERSON = re.compile(r"\b(i|my|me)\b", re.IGNORECASE)


def _extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".docx":
        from docx import Document  # type: ignore
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs if (p.text or "").strip()]
        for table in doc.tables:
            for row in table.rows:
                parts.append(" | ".join((c.text or "").strip() for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        text = _extract_pdf(path)
        if not text.strip():
            raise ValueError(
                "No extractable text in the PDF (it may be a scanned image). "
                "Export a text-based PDF or a .docx, or run OCR first."
            )
        return text
    if ext in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="ignore")
    raise ValueError(f"Unsupported CV format '{ext}'. Use .docx, .pdf, .txt or .md.")


def _extract_pdf(path: Path) -> str:
    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(str(path)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except ImportError:
        pass
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except ImportError as exc:
            raise ValueError(
                "No PDF reader available (install pdfplumber or pypdf), "
                "or convert the CV to .docx/.txt."
            ) from exc
    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _resolve_path(filepath: str) -> Optional[Path]:
    import os
    fp = (filepath or "").strip().strip('"')
    candidates = [fp]
    norm = fp.replace("\\", "/")
    home = os.path.expanduser("~").replace("\\", "/")
    if norm.startswith("Desktop/") or norm.startswith("~/"):
        candidates.append(f"{home}/{norm.lstrip('~/')}" if norm.startswith("~/")
                          else f"{home}/{norm}")
    for cand in candidates:
        try:
            p = Path(cand)
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _coverage(text_low: str, keywords: List[str]) -> Dict[str, Any]:
    present = [k for k in keywords if k.lower() in text_low]
    missing = [k for k in keywords if k.lower() not in text_low]
    pct = 100 * len(present) // max(1, len(keywords))
    return {"present": present, "missing": missing, "percent": pct}


class CvAuditTool(BaseTool):
    def __init__(self, store_factory: Optional[Callable[[], Any]] = None):
        self._store_factory = store_factory
        self._store = None

    @property
    def name(self) -> str:
        return "cv_audit"

    @property
    def description(self) -> str:
        return (
            "Audit a local CV/resume file (.docx, .pdf, .txt or .md). Returns ATS "
            "keyword coverage, structure gaps, quantification and weak-language "
            "signals, and senior/architect-level readiness — grounded in the saved "
            "career profile's own skills. Read-only; does not rewrite or invent "
            "content. Use when the user asks to review, audit or ATS-check a CV."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "filepath": {"type": "string", "description": "Path to the CV file."},
                "target_role": {
                    "type": "string",
                    "description": "solution_architect_net | banking_payments | both (default)",
                },
            },
            "required": ["filepath"],
        }

    def _profile_skills(self) -> List[str]:
        try:
            if self._store is None and self._store_factory is not None:
                self._store = self._store_factory()
            elif self._store is None:
                from agent.career_profile import CareerProfileStore
                self._store = CareerProfileStore()
            profile = self._store.get_profile()
            skills: List[str] = []
            for key in ("technical", "architecture", "leadership", "tools"):
                skills.extend(profile["skills"][key])
            return skills
        except Exception:
            return []

    def execute(self, filepath: str = "", target_role: str = "both", **_ignored) -> Dict[str, Any]:
        path = _resolve_path(filepath)
        if path is None:
            return {"content": f"CV not found: {filepath}", "is_error": True}
        try:
            text = _extract_text(path)
        except Exception as exc:
            return {"content": f"Could not read CV ({path.name}): {exc}", "is_error": True}

        low = text.lower()
        words = re.findall(r"\b\w+\b", text)
        word_count = len(words)

        role = (target_role or "both").lower().strip()
        if "bank" in role or "payment" in role:
            packs = ["banking_payments", "ats_general"]
        elif "architect" in role or "net" in role or ".net" in role:
            packs = ["solution_architect_net", "ats_general"]
        else:
            packs = ["solution_architect_net", "banking_payments", "ats_general"]

        lines: List[str] = [
            f"CV AUDIT — {path.name}",
            f"Length: ~{word_count} words"
            + ("  (short — aim 450-900 for most roles)" if word_count < 350
               else "  (long — consider trimming to ~2 pages)" if word_count > 1200 else ""),
            "",
            "## ATS keyword coverage",
        ]
        for pack in packs:
            cov = _coverage(low, ROLE_KEYWORDS[pack])
            lines.append(f"- {pack}: ~{cov['percent']}% "
                         f"({len(cov['present'])}/{len(ROLE_KEYWORDS[pack])})")
            if cov["missing"]:
                lines.append("    missing/weak: " + ", ".join(cov["missing"][:12]))

        profile_skills = self._profile_skills()
        if profile_skills:
            cov = _coverage(low, profile_skills)
            lines.append("")
            lines.append("## Your saved skills vs. this CV")
            lines.append(f"- covered: ~{cov['percent']}% "
                         f"({len(cov['present'])}/{len(profile_skills)})")
            if cov["missing"]:
                lines.append("    not shown on CV (add ONLY where real): "
                             + ", ".join(cov["missing"][:15]))
        else:
            lines.append("")
            lines.append("## Your saved skills vs. this CV")
            lines.append("- (no skills saved in the Master Career Profile yet — "
                         "use career_profile_set so audits can compare.)")

        # Structure
        lines.append("")
        lines.append("## Structure")
        found_sections = {
            label: any(h in low for h in hints)
            for label, hints in _SECTION_HINTS.items()
        }
        for label, ok in found_sections.items():
            lines.append(f"- {'OK ' if ok else 'GAP'}: {label} section")
        lines.append(f"- {'OK ' if _EMAIL.search(text) else 'GAP'}: contact email")
        lines.append(f"- {'OK ' if _PHONE.search(text) else 'GAP'}: phone number")

        # Quality signals
        quant_hits = len(_QUANT.findall(text))
        weak_hits = [p for p in _WEAK_PHRASES if p in low]
        verb_hits = sum(1 for w in words if w.lower() in _STRONG_VERBS)
        first_person = len(_FIRST_PERSON.findall(text))
        lines.append("")
        lines.append("## Quality signals")
        lines.append(f"- Quantified results (numbers/%, $): {quant_hits}"
                     + ("  — add more measurable impact" if quant_hits < 5 else "  — good"))
        lines.append(f"- Strong action verbs: {verb_hits}"
                     + ("  — lead bullets with achievements" if verb_hits < 6 else "  — good"))
        if weak_hits:
            lines.append("- Weak phrasing found: " + ", ".join(weak_hits)
                         + "  — rewrite as achievements")
        if first_person > 3:
            lines.append(f"- First-person pronouns ({first_person}): CVs usually omit I/my/me")

        # Senior readiness
        arch_signal = any(k in low for k in (
            "architect", "architecture", "system design", "scalab", "high availability",
            "distributed", "microservice",
        ))
        lead_signal = any(k in low for k in (
            "led", "mentor", "team of", "stakeholder", "managed", "line manage",
        ))
        lines.append("")
        lines.append("## Senior / architect readiness")
        lines.append(f"- {'OK ' if arch_signal else 'GAP'}: architecture / system-design signal")
        lines.append(f"- {'OK ' if lead_signal else 'GAP'}: leadership / stakeholder signal")

        lines.append("")
        lines.append("## Honest notes")
        lines.append("- Keyword/structure coverage only — not a guarantee of ATS pass.")
        lines.append("- Add a missing keyword ONLY if it reflects real experience.")
        lines.append("- Tables/columns can break some ATS parsers; keep an ATS-plain .docx too.")

        return {"content": "\n".join(lines), "is_error": False}

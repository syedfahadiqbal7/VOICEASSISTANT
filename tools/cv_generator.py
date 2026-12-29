"""Host-side CV / resume generator (Career Phase 1 / Phase B).

Builds an ATS-friendly CV from the saved Master Career Profile, in Word
(``.docx``), PDF (``.pdf``), and a LinkedIn headline + About text. It runs
in-process (like the other career tools) because it reads the encrypted
``history/`` profile store that sandboxed plugins cannot reach.

Design rules (same spine as the rest of the Career workspace):
  * NEVER invents, exaggerates or guesses content. Every line comes from the
    user's own saved profile. If the profile is too sparse to make a real CV,
    the tool refuses and tells the user to fill it in via ``career_profile_set``
    first — it does not emit a fake/placeholder CV.
  * The profile deliberately never stores email / phone / ID numbers. So a
    complete CV can be produced by passing ``email`` / ``phone`` as call-only
    arguments; they are used for this one output and are NOT persisted anywhere.
  * ATS-friendly output: single column, standard fonts, real headings and
    bullet lists, no text boxes / images / multi-column tables that break
    resume parsers.
  * Writing files is a mutating action, so the call passes through the normal
    security gate before anything is written (see ConversationManager /
    PlanExecutor). Output stays under the user's own ``Desktop/ForJob/CV/``.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from tools.base import BaseTool

# Reuse the host-side keyword packs from the audit tool (host code importing
# host code is fine; plugin code is never imported into the host process).
try:
    from tools.cv_audit import ROLE_KEYWORDS
except Exception:  # pragma: no cover - defensive, keeps the tool importable
    ROLE_KEYWORDS = {}

_EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.]+$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_VALID_FORMATS = {"docx", "pdf", "both", "linkedin", "all"}


def _clean(value: Any, max_len: int = 400) -> str:
    """Trim and strip control characters from a single call-only free-text value."""
    if value is None:
        return ""
    text = str(value).strip()
    text = _CONTROL_RE.sub("", text)
    return text[:max_len]


def _safe_filename(name: str, fallback: str = "Candidate") -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._-")
    return base or fallback


def _contact_line(profile: Dict[str, Any], email: str, phone: str) -> List[str]:
    personal = profile["personal"]
    parts: List[str] = []
    if personal.get("location"):
        parts.append(personal["location"])
    if email:
        parts.append(email)
    if phone:
        parts.append(phone)
    for key in ("linkedin_url", "github_url", "website_url"):
        if personal.get(key):
            parts.append(personal[key])
    return parts


def _skill_groups(profile: Dict[str, Any], target_role: str) -> List[Tuple[str, List[str]]]:
    """Return non-empty skill groups, reordering ONLY among skills the user has."""
    skills = profile["skills"]
    labels = [
        ("Technical", "technical"),
        ("Architecture", "architecture"),
        ("Leadership", "leadership"),
        ("Tools", "tools"),
    ]
    role = (target_role or "").lower().strip()
    pack: List[str] = []
    if "bank" in role or "payment" in role:
        pack = ROLE_KEYWORDS.get("banking_payments", [])
    elif "architect" in role or "net" in role:
        pack = ROLE_KEYWORDS.get("solution_architect_net", [])
    pack_low = {k.lower() for k in pack}

    def ordered(items: List[str]) -> List[str]:
        if not pack_low:
            return list(items)
        matched = [s for s in items if s.lower() in pack_low]
        rest = [s for s in items if s.lower() not in pack_low]
        return matched + rest  # never adds skills, only reorders existing ones

    groups: List[Tuple[str, List[str]]] = []
    for label, key in labels:
        values = skills.get(key) or []
        if values:
            groups.append((label, ordered(values)))
    return groups


def _experience_entries(profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Experience list, prepending the current role if it is not already listed."""
    entries = [dict(e) for e in (profile.get("experience") or [])]
    current = profile.get("current") or {}
    cur_title = (current.get("title") or "").strip()
    cur_employer = (current.get("employer") or "").strip()
    if cur_title or cur_employer:
        already = any(
            (e.get("title", "").strip().casefold() == cur_title.casefold()
             and e.get("employer", "").strip().casefold() == cur_employer.casefold())
            for e in entries
        )
        if not already:
            entries.insert(0, {
                "title": cur_title,
                "employer": cur_employer,
                "location": "",
                "start": "",
                "end": "Present",
                "highlights": list(current.get("responsibilities") or []),
            })
    return entries


def _span(entry: Dict[str, Any]) -> str:
    start = (entry.get("start") or "").strip()
    end = (entry.get("end") or "").strip()
    if start and end:
        return f"{start} – {end}"
    return start or end or ""


def _linkedin_headline(profile: Dict[str, Any]) -> str:
    headline = (profile["personal"].get("headline") or "").strip()
    if headline:
        return headline[:220]
    title = (profile["current"].get("title") or "").strip()
    employer = (profile["current"].get("employer") or "").strip()
    if title and employer:
        return f"{title} at {employer}"[:220]
    return title[:220]


def _linkedin_about(profile: Dict[str, Any]) -> str:
    lines: List[str] = []
    summary = (profile.get("summary") or "").strip()
    if summary:
        lines.append(summary)
    yrs = profile.get("years_experience")
    cur_title = (profile["current"].get("title") or "").strip()
    if yrs is not None and cur_title:
        lines.append(f"\nCurrently working as {cur_title} with ~{yrs:g} years of experience.")
    elif yrs is not None:
        lines.append(f"\n~{yrs:g} years of professional experience.")
    tech = profile["skills"].get("technical") or []
    arch = profile["skills"].get("architecture") or []
    core = tech[:8] + arch[:5]
    if core:
        lines.append("\nCore skills: " + ", ".join(core) + ".")
    certs = profile.get("certifications") or []
    if certs:
        lines.append("Certifications: " + ", ".join(certs) + ".")
    prefs = profile.get("preferences") or {}
    locs = prefs.get("preferred_locations") or prefs.get("preferred_countries") or []
    if locs:
        lines.append("Open to opportunities in: " + ", ".join(locs[:6]) + ".")
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- #
# Renderers
# --------------------------------------------------------------------------- #

def _render_docx(profile: Dict[str, Any], out_path: Path, email: str, phone: str,
                 target_role: str) -> None:
    from docx import Document  # type: ignore
    from docx.shared import Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    personal = profile["personal"]
    doc = Document()

    # Base font (ATS-safe).
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)

    # Name.
    name = personal.get("full_name") or "Candidate"
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = h.add_run(name)
    run.bold = True
    run.font.size = Pt(20)

    headline = (personal.get("headline") or profile["current"].get("title") or "").strip()
    if headline:
        hp = doc.add_paragraph()
        hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = hp.add_run(headline)
        r.font.size = Pt(11.5)
        r.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)

    contact = _contact_line(profile, email, phone)
    if contact:
        cp = doc.add_paragraph()
        cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cp.add_run("  |  ".join(contact)).font.size = Pt(9.5)

    def section(title: str) -> None:
        p = doc.add_paragraph()
        r = p.add_run(title.upper())
        r.bold = True
        r.font.size = Pt(12)
        r.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)

    summary = (profile.get("summary") or "").strip()
    if summary:
        section("Professional Summary")
        doc.add_paragraph(summary)

    groups = _skill_groups(profile, target_role)
    if groups:
        section("Core Skills")
        for label, values in groups:
            p = doc.add_paragraph()
            p.add_run(f"{label}: ").bold = True
            p.add_run(", ".join(values))

    entries = _experience_entries(profile)
    if entries:
        section("Professional Experience")
        for e in entries:
            head = doc.add_paragraph()
            title = (e.get("title") or "").strip()
            employer = (e.get("employer") or "").strip()
            line = " — ".join(x for x in (title, employer) if x)
            head.add_run(line).bold = True
            meta = " | ".join(x for x in (e.get("location", "").strip(), _span(e)) if x)
            if meta:
                mp = doc.add_paragraph()
                mr = mp.add_run(meta)
                mr.italic = True
                mr.font.size = Pt(9.5)
            for hl in (e.get("highlights") or []):
                if hl.strip():
                    doc.add_paragraph(hl.strip(), style="List Bullet")

    projects = profile.get("projects") or []
    if projects:
        section("Projects")
        for pr in projects:
            p = doc.add_paragraph()
            p.add_run((pr.get("name") or "").strip()).bold = True
            if pr.get("url"):
                p.add_run(f"  ({pr['url']})").font.size = Pt(9)
            if pr.get("description"):
                doc.add_paragraph(pr["description"].strip())
            if pr.get("tech"):
                tp = doc.add_paragraph()
                tp.add_run("Tech: ").bold = True
                tp.add_run(", ".join(pr["tech"]))

    certs = profile.get("certifications") or []
    if certs:
        section("Certifications")
        for c in certs:
            doc.add_paragraph(c, style="List Bullet")

    education = profile.get("education") or []
    if education:
        section("Education")
        for ed in education:
            p = doc.add_paragraph()
            p.add_run((ed.get("degree") or "").strip()).bold = True
            tail = " | ".join(x for x in (ed.get("institution", "").strip(),
                                          ed.get("year", "").strip()) if x)
            if tail:
                p.add_run(f"  —  {tail}")

    doc.save(str(out_path))


def _render_pdf(profile: Dict[str, Any], out_path: Path, email: str, phone: str,
                target_role: str) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib import colors
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, ListFlowable, ListItem,
    )

    personal = profile["personal"]
    styles = getSampleStyleSheet()
    accent = colors.HexColor("#1F4E79")

    name_style = ParagraphStyle("CVName", parent=styles["Title"], fontSize=20,
                                alignment=TA_CENTER, spaceAfter=2)
    headline_style = ParagraphStyle("CVHeadline", parent=styles["Normal"], fontSize=11.5,
                                     alignment=TA_CENTER, textColor=accent, spaceAfter=2)
    contact_style = ParagraphStyle("CVContact", parent=styles["Normal"], fontSize=9,
                                   alignment=TA_CENTER, textColor=colors.HexColor("#444444"))
    section_style = ParagraphStyle("CVSection", parent=styles["Heading2"], fontSize=12,
                                   textColor=accent, spaceBefore=10, spaceAfter=3)
    body_style = ParagraphStyle("CVBody", parent=styles["Normal"], fontSize=10,
                                leading=13, spaceAfter=2)
    bullet_style = ParagraphStyle("CVBullet", parent=body_style, leftIndent=6)

    def esc(text: str) -> str:
        return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    story: List[Any] = []
    story.append(Paragraph(esc(personal.get("full_name") or "Candidate"), name_style))
    headline = (personal.get("headline") or profile["current"].get("title") or "").strip()
    if headline:
        story.append(Paragraph(esc(headline), headline_style))
    contact = _contact_line(profile, email, phone)
    if contact:
        story.append(Paragraph(esc("  |  ".join(contact)), contact_style))
    story.append(Spacer(1, 4))

    def section(title: str) -> None:
        story.append(Paragraph(esc(title.upper()), section_style))

    summary = (profile.get("summary") or "").strip()
    if summary:
        section("Professional Summary")
        story.append(Paragraph(esc(summary), body_style))

    groups = _skill_groups(profile, target_role)
    if groups:
        section("Core Skills")
        for label, values in groups:
            story.append(Paragraph(f"<b>{esc(label)}:</b> {esc(', '.join(values))}", body_style))

    entries = _experience_entries(profile)
    if entries:
        section("Professional Experience")
        for e in entries:
            title = (e.get("title") or "").strip()
            employer = (e.get("employer") or "").strip()
            line = " — ".join(x for x in (title, employer) if x)
            story.append(Paragraph(f"<b>{esc(line)}</b>", body_style))
            meta = " | ".join(x for x in (e.get("location", "").strip(), _span(e)) if x)
            if meta:
                story.append(Paragraph(f"<i>{esc(meta)}</i>", bullet_style))
            highlights = [hl.strip() for hl in (e.get("highlights") or []) if hl.strip()]
            if highlights:
                story.append(ListFlowable(
                    [ListItem(Paragraph(esc(hl), bullet_style)) for hl in highlights],
                    bulletType="bullet", start="•", leftIndent=12,
                ))

    projects = profile.get("projects") or []
    if projects:
        section("Projects")
        for pr in projects:
            head = (pr.get("name") or "").strip()
            if pr.get("url"):
                head += f"  ({pr['url']})"
            story.append(Paragraph(f"<b>{esc(head)}</b>", body_style))
            if pr.get("description"):
                story.append(Paragraph(esc(pr["description"].strip()), bullet_style))
            if pr.get("tech"):
                story.append(Paragraph(f"<b>Tech:</b> {esc(', '.join(pr['tech']))}", bullet_style))

    certs = profile.get("certifications") or []
    if certs:
        section("Certifications")
        story.append(ListFlowable(
            [ListItem(Paragraph(esc(c), bullet_style)) for c in certs],
            bulletType="bullet", start="•", leftIndent=12,
        ))

    education = profile.get("education") or []
    if education:
        section("Education")
        for ed in education:
            degree = (ed.get("degree") or "").strip()
            tail = " | ".join(x for x in (ed.get("institution", "").strip(),
                                          ed.get("year", "").strip()) if x)
            text = f"<b>{esc(degree)}</b>" + (f"  —  {esc(tail)}" if tail else "")
            story.append(Paragraph(text, body_style))

    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4,
        leftMargin=16 * mm, rightMargin=16 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f"{personal.get('full_name') or 'Candidate'} CV",
    )
    doc.build(story)


class CvGenerateTool(BaseTool):
    def __init__(self, store_factory: Optional[Callable[[], Any]] = None):
        self._store_factory = store_factory
        self._store = None

    @property
    def name(self) -> str:
        return "cv_generate"

    @property
    def description(self) -> str:
        return (
            "Generate an ATS-friendly CV/resume from the saved Master Career "
            "Profile: a Word (.docx), a PDF, and a LinkedIn headline + About "
            "section. Output goes to Desktop/ForJob/CV/. Uses ONLY the user's "
            "real saved profile data — never invents, exaggerates or adds "
            "experience, skills or achievements. If the profile is too incomplete, "
            "it refuses and says what to fill in first. The profile never stores "
            "email/phone; pass them as 'email'/'phone' to include them (they are "
            "used only for this file and are not saved). Use when the user asks to "
            "create, build, generate or export their CV, resume, or LinkedIn "
            "headline/About from their profile."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "description": "docx | pdf | both | linkedin | all (default all).",
                },
                "target_role": {
                    "type": "string",
                    "description": (
                        "Optional focus: solution_architect_net | banking_payments. "
                        "Only reorders the user's existing skills to surface the most "
                        "relevant ones first; never adds new skills."
                    ),
                },
                "email": {
                    "type": "string",
                    "description": "Contact email for the CV header (call-only; not stored).",
                },
                "phone": {
                    "type": "string",
                    "description": "Contact phone for the CV header (call-only; not stored).",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Optional output directory. Default Desktop/ForJob/CV/. "
                        "Must be inside your user home folder."
                    ),
                },
            },
            "required": [],
        }

    def _get_store(self):
        if self._store is None:
            if self._store_factory is not None:
                self._store = self._store_factory()
            else:
                from agent.career_profile import CareerProfileStore
                self._store = CareerProfileStore()
        return self._store

    @staticmethod
    def _resolve_out_dir(path: str) -> Path:
        """Resolve the output directory, confined to the user's home folder."""
        home = Path(os.path.expanduser("~")).resolve()
        if path and path.strip():
            candidate = Path(path.strip().strip('"').strip("'")).expanduser()
            resolved = (candidate if candidate.is_absolute() else home / candidate).resolve()
            try:
                resolved.relative_to(home)
            except ValueError:
                raise ValueError(
                    "Output path must be inside your user home folder "
                    f"({home}). Refusing to write to {resolved}."
                )
            return resolved
        return home / "Desktop" / "ForJob" / "CV"

    def execute(self, format: str = "all", target_role: str = "", email: str = "",
                phone: str = "", path: str = "", **_ignored) -> Dict[str, Any]:
        fmt = (format or "all").lower().strip()
        if fmt not in _VALID_FORMATS:
            return {
                "content": f"Unknown format '{format}'. Use: {', '.join(sorted(_VALID_FORMATS))}.",
                "is_error": True,
            }

        email = _clean(email, 160)
        phone = _clean(phone, 60)
        target_role = _clean(target_role, 80)
        if email and not _EMAIL_RE.match(email):
            return {"content": f"'{email}' is not a valid email address.", "is_error": True}

        try:
            profile = self._get_store().get_profile()
        except Exception as exc:
            return {"content": f"Could not read career profile: {exc}", "is_error": True}

        # Refuse to fabricate: require real identity + at least some substance.
        full_name = (profile["personal"].get("full_name") or "").strip()
        has_substance = bool(
            (profile.get("summary") or "").strip()
            or profile.get("experience")
            or (profile["current"].get("title") or "").strip()
            or any(profile["skills"].get(k) for k in ("technical", "architecture", "leadership", "tools"))
        )
        missing: List[str] = []
        if not full_name:
            missing.append("personal.full_name")
        if not has_substance:
            missing.append("summary / experience / current.title / skills")
        if missing:
            return {
                "content": (
                    "Not enough saved profile data to build a real CV without inventing "
                    "content. Please add the following via career_profile_set first "
                    "(do not guess): " + ", ".join(missing)
                ),
                "is_error": True,
            }

        try:
            out_dir = self._resolve_out_dir(path)
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"content": f"Could not create output folder {out_dir}: {exc}", "is_error": True}

        base = _safe_filename(full_name)
        stamp = datetime.now().strftime("%Y%m%d")
        want_docx = fmt in ("docx", "both", "all")
        want_pdf = fmt in ("pdf", "both", "all")
        want_linkedin = fmt in ("linkedin", "all")

        written: List[str] = []
        errors: List[str] = []

        if want_docx:
            docx_path = out_dir / f"{base}_CV_{stamp}.docx"
            try:
                _render_docx(profile, docx_path, email, phone, target_role)
                written.append(str(docx_path))
            except ImportError:
                errors.append("Word (.docx) skipped: python-docx not installed (pip install python-docx).")
            except Exception as exc:
                errors.append(f"Word (.docx) failed: {exc}")

        if want_pdf:
            pdf_path = out_dir / f"{base}_CV_{stamp}.pdf"
            try:
                _render_pdf(profile, pdf_path, email, phone, target_role)
                written.append(str(pdf_path))
            except ImportError:
                errors.append("PDF skipped: reportlab not installed (pip install reportlab).")
            except Exception as exc:
                errors.append(f"PDF failed: {exc}")

        linkedin_headline = _linkedin_headline(profile)
        linkedin_about = _linkedin_about(profile)
        if want_linkedin:
            txt_path = out_dir / f"{base}_LinkedIn_{stamp}.txt"
            try:
                txt_path.write_text(
                    "LINKEDIN HEADLINE\n"
                    f"{linkedin_headline}\n\n"
                    "LINKEDIN ABOUT\n"
                    f"{linkedin_about}\n",
                    encoding="utf-8",
                )
                written.append(str(txt_path))
            except OSError as exc:
                errors.append(f"LinkedIn text failed: {exc}")

        if not written:
            return {
                "content": "CV generation produced no files.\n" + "\n".join(errors),
                "is_error": True,
            }

        lines: List[str] = ["CV generated from your Master Career Profile (real data only):", ""]
        for w in written:
            lines.append(f"  • {w}")
        if want_linkedin:
            lines += [
                "",
                "LinkedIn headline:",
                f"  {linkedin_headline}",
                "",
                "LinkedIn About:",
                linkedin_about,
            ]
        if not (email or phone):
            lines += [
                "",
                "Note: your profile does not store email/phone (by design). The CV has "
                "no contact email/phone — re-run with email=... phone=... to include them.",
            ]
        if errors:
            lines += ["", "Warnings:"] + [f"  - {e}" for e in errors]
        lines += [
            "",
            "Honest notes: content is taken only from your saved profile — review it, "
            "and add any real detail that is missing via career_profile_set. Keep the "
            ".docx as your ATS-plain copy.",
        ]
        return {"content": "\n".join(lines), "is_error": False}

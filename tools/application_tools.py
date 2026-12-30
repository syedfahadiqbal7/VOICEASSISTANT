"""Host-side application-prep tools (Career Phase 3).

  * cover_letter     — MUTATING (gated): write a tailored, honest cover letter
                       (.docx/.pdf) for a job, from the Master Career Profile.
  * application_prep — read-only: assemble an application pack (match summary, CV
                       recommendation, cover-letter draft, profile-sourced answers
                       to common questions, and a checklist).

Neither ever submits an application or fills an external portal. Content is drawn
only from the profile and the job — never fabricated. Cover-letter output is
confined to the user's home folder.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .base import BaseTool


def _clean(value: Any, n: int = 200) -> str:
    return ("" if value is None else str(value)).strip()[:n]


def _safe_filename(name: str, fallback: str = "Candidate") -> str:
    keep = "".join(c for c in (name or "") if c.isalnum() or c in " _-").strip().replace(" ", "_")
    return keep[:60] or fallback


class _AppToolBase(BaseTool):
    def __init__(self, profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory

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

    def _resolve_job(self, kwargs: Dict[str, Any]):
        """Return (job_or_None, error_or_None) from job_id or pasted fields."""
        job_id = _clean(kwargs.get("job_id"), 80)
        if job_id:
            try:
                saved = self._jobs().get(job_id)
            except Exception:
                saved = None
            if not saved:
                return None, f"No saved job with id {job_id}. Use job_list to see ids."
            return saved, None
        if kwargs.get("title") or kwargs.get("description") or kwargs.get("company"):
            return {
                "title": _clean(kwargs.get("title"), 160),
                "company": _clean(kwargs.get("company"), 160),
                "description": _clean(kwargs.get("description"), 4000),
            }, None
        return None, None

    def _score(self, profile: Dict[str, Any], job: Optional[Dict[str, Any]]):
        if not job:
            return None
        try:
            from agent.job_matcher import score_job
            return score_job(profile, job)
        except Exception:
            return None


class ApplicationPrepTool(_AppToolBase):
    """Read-only: assemble an application prep pack for a job."""

    @property
    def name(self) -> str:
        return "application_prep"

    @property
    def description(self) -> str:
        return ("Assemble an application prep pack for a job (saved job_id or a pasted "
                "role): match summary, CV recommendation, a cover-letter draft, answers "
                "to common application questions from your profile, and a checklist. "
                "Read-only; never submits an application.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "A saved job's id (optional)."},
                "title": {"type": "string", "description": "Role title, if not using a saved job."},
                "company": {"type": "string", "description": "Company name (optional)."},
                "description": {"type": "string", "description": "Pasted job description (optional)."},
            },
            "required": [],
        }

    def execute(self, **kwargs) -> Dict[str, Any]:
        try:
            profile = self._profile().get_profile()
        except Exception as exc:
            return {"content": f"Could not read your career profile: {exc}", "is_error": True}
        job, err = self._resolve_job(kwargs)
        if err:
            return {"content": err, "is_error": True}
        from agent.cover_letter import build_application_pack, render_application_pack
        pack = build_application_pack(profile, job, self._score(profile, job))
        return {"content": render_application_pack(pack)}


class CoverLetterTool(_AppToolBase):
    """Mutating (gated): write a tailored cover letter (.docx/.pdf)."""

    @property
    def name(self) -> str:
        return "cover_letter"

    @property
    def description(self) -> str:
        return ("Write a tailored, honest cover letter (.docx and/or .pdf) for a job "
                "(saved job_id or a pasted role) from your Master Career Profile. Uses "
                "only real profile facts. Output goes to Desktop/ForJob/Applications/. "
                "Does not submit anything.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "A saved job's id (optional)."},
                "title": {"type": "string", "description": "Role title, if not using a saved job."},
                "company": {"type": "string", "description": "Company name (optional)."},
                "description": {"type": "string", "description": "Pasted job description (optional)."},
                "format": {"type": "string", "description": "docx | pdf | both | text (default both)."},
                "email": {"type": "string", "description": "Contact email to print on the letter (optional, not stored)."},
                "phone": {"type": "string", "description": "Contact phone to print on the letter (optional, not stored)."},
                "path": {"type": "string", "description": "Output dir (optional). Must be inside your home folder."},
            },
            "required": [],
        }

    @staticmethod
    def _resolve_out_dir(path: str) -> Path:
        home = Path(os.path.expanduser("~")).resolve()
        candidate = _clean(path, 400)
        if candidate:
            resolved = (Path(candidate) if Path(candidate).is_absolute() else home / candidate).resolve()
            try:
                resolved.relative_to(home)
            except ValueError:
                raise ValueError(f"Output path must be inside your user home folder ({home}).")
            return resolved
        return home / "Desktop" / "ForJob" / "Applications"

    def execute(self, **kwargs) -> Dict[str, Any]:
        try:
            profile = self._profile().get_profile()
        except Exception as exc:
            return {"content": f"Could not read your career profile: {exc}", "is_error": True}
        job, err = self._resolve_job(kwargs)
        if err:
            return {"content": err, "is_error": True}

        from agent.cover_letter import build_cover_letter
        text = build_cover_letter(profile, job, self._score(profile, job),
                                  email=_clean(kwargs.get("email"), 120),
                                  phone=_clean(kwargs.get("phone"), 60))

        fmt = (_clean(kwargs.get("format"), 10) or "both").lower()
        if fmt == "text":
            return {"content": text}
        if fmt not in ("docx", "pdf", "both"):
            fmt = "both"

        try:
            out_dir = self._resolve_out_dir(kwargs.get("path", ""))
            out_dir.mkdir(parents=True, exist_ok=True)
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}
        except Exception as exc:
            return {"content": f"Could not prepare the output folder: {exc}", "is_error": True}

        name = _safe_filename((profile.get("personal") or {}).get("full_name") or "Candidate")
        company = _safe_filename((job or {}).get("company") or "Role", "Role")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"{name}_CoverLetter_{company}_{stamp}"
        written = []

        if fmt in ("docx", "both"):
            try:
                self._write_docx(text, out_dir / f"{base}.docx")
                written.append(str(out_dir / f"{base}.docx"))
            except ImportError:
                return {"content": "python-docx is not installed; cannot write .docx. Try format='text'.",
                        "is_error": True}
            except Exception as exc:
                return {"content": f"Could not write the .docx: {exc}", "is_error": True}
        if fmt in ("pdf", "both"):
            try:
                self._write_pdf(text, out_dir / f"{base}.pdf")
                written.append(str(out_dir / f"{base}.pdf"))
            except ImportError:
                if not written:
                    return {"content": "reportlab is not installed; cannot write .pdf. Try format='text' or 'docx'.",
                            "is_error": True}
            except Exception as exc:
                if not written:
                    return {"content": f"Could not write the .pdf: {exc}", "is_error": True}

        return {"content": "Cover letter written:\n" + "\n".join(f"  - {p}" for p in written)
                + "\n\nReview and personalise it before sending. Nothing was submitted."}

    @staticmethod
    def _write_docx(text: str, path: Path) -> None:
        from docx import Document  # type: ignore
        from docx.shared import Pt
        doc = Document()
        style = doc.styles["Normal"]
        style.font.name = "Calibri"
        style.font.size = Pt(11)
        for block in text.split("\n"):
            doc.add_paragraph(block)
        doc.save(str(path))

    @staticmethod
    def _write_pdf(text: str, path: Path) -> None:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
        styles = getSampleStyleSheet()
        body = styles["BodyText"]
        doc = SimpleDocTemplate(str(path), pagesize=A4,
                                leftMargin=22 * mm, rightMargin=22 * mm,
                                topMargin=20 * mm, bottomMargin=20 * mm)
        flow = []
        for block in text.split("\n"):
            if block.strip():
                safe = block.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                flow.append(Paragraph(safe, body))
            else:
                flow.append(Spacer(1, 6))
        doc.build(flow)

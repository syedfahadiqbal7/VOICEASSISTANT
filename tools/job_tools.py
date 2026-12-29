"""Host-side tools for Career Phase 2 job matching and tracking.

These run in-process (like the other career tools) because they read the
encrypted Master Career Profile and the encrypted job store under ``history/``.

Tools:
  * ``job_score``      — read-only: score a pasted job description against the
                         saved profile and explain the fit. Zero setup.
  * ``job_save``       — mutating: score and save a job to the local tracker.
  * ``job_list``       — read-only: list tracked jobs, ranked by fit score.
  * ``job_set_status`` — mutating: update a tracked job's status / notes.

Nothing here contacts a job board or submits an application. Discovery sources
(Adzuna / Jooble APIs and email job-alerts) are built in a later increment.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from tools.base import BaseTool


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class _JobToolBase(BaseTool):
    def __init__(self, profile_store_factory: Optional[Callable[[], Any]] = None,
                 job_store_factory: Optional[Callable[[], Any]] = None):
        self._profile_factory = profile_store_factory
        self._job_factory = job_store_factory
        self._profile_store = None
        self._job_store = None

    def _profile(self):
        if self._profile_store is None:
            if self._profile_factory is not None:
                self._profile_store = self._profile_factory()
            else:
                from agent.career_profile import CareerProfileStore
                self._profile_store = CareerProfileStore()
        return self._profile_store

    def _jobs(self):
        if self._job_store is None:
            if self._job_factory is not None:
                self._job_store = self._job_factory()
            else:
                from agent.job_store import JobStore
                self._job_store = JobStore()
        return self._job_store

    @staticmethod
    def _job_from_args(args: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "source": (args.get("source") or "manual"),
            "external_id": args.get("external_id") or "",
            "title": args.get("title") or "",
            "company": args.get("company") or "",
            "location": args.get("location") or "",
            "url": args.get("url") or "",
            "description": args.get("description") or "",
            "salary_text": args.get("salary_text") or "",
            "salary_min": _num(args.get("salary_min")),
            "salary_max": _num(args.get("salary_max")),
            "currency": args.get("currency") or "",
            "posted": args.get("posted") or "",
        }

    @staticmethod
    def _format_score(job: Dict[str, Any], result: Dict[str, Any]) -> str:
        head = " @ ".join(x for x in (job.get("title", ""), job.get("company", "")) if x) or "(job)"
        lines = [f"Match score: {result['score']}/100  —  {head}"]
        if job.get("location"):
            lines.append(f"Location: {job['location']}")
        if result["matched_skills"]:
            lines.append("Your matching skills: " + ", ".join(result["matched_skills"][:15]))
        if result["fit_reasons"]:
            lines.append("")
            lines.append("Why this score:")
            for r in result["fit_reasons"]:
                lines.append(f"  • {r}")
        if result["concerns"]:
            lines.append("")
            lines.append("Concerns / gaps (honest — do not pad your CV to hide these):")
            for c in result["concerns"]:
                lines.append(f"  • {c}")
        return "\n".join(lines)


class JobScoreTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_score"

    @property
    def description(self) -> str:
        return (
            "Score a single job posting against the saved Master Career Profile "
            "and explain the fit (0-100): which of YOUR real skills it mentions, "
            "which role keywords it emphasises that you lack (honest gaps), and "
            "seniority / location / salary fit. Read-only — does not save anything "
            "or contact any job board. Use when the user pastes a job description "
            "or asks 'is this job a good fit for me?'."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Job title."},
                "description": {"type": "string", "description": "Full job description / requirements text."},
                "company": {"type": "string"},
                "location": {"type": "string"},
                "salary_min": {"type": "number"},
                "salary_max": {"type": "number"},
                "currency": {"type": "string"},
            },
            "required": [],
        }

    def execute(self, **args) -> Dict[str, Any]:
        job = self._job_from_args(args)
        if not (job["title"] or job["description"]):
            return {"content": "Provide at least a job title or description to score.", "is_error": True}
        try:
            from agent.job_matcher import score_job
            profile = self._profile().get_profile()
            result = score_job(profile, job)
        except Exception as exc:
            return {"content": f"Could not score the job: {exc}", "is_error": True}
        return {"content": self._format_score(job, result), "is_error": False}


class JobSaveTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_save"

    @property
    def description(self) -> str:
        return (
            "Score a job against the saved profile and SAVE it to the local job "
            "tracker (encrypted, on this machine only). Deduplicates by source + "
            "url/id, and preserves any status you already set. Does not contact a "
            "job board or apply. Use when the user asks to save, track or add a job."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string"},
                "company": {"type": "string"},
                "location": {"type": "string"},
                "url": {"type": "string"},
                "source": {"type": "string", "description": "Where it came from (e.g. manual, adzuna)."},
                "external_id": {"type": "string"},
                "salary_min": {"type": "number"},
                "salary_max": {"type": "number"},
                "currency": {"type": "string"},
                "posted": {"type": "string"},
            },
            "required": [],
        }

    def execute(self, **args) -> Dict[str, Any]:
        job = self._job_from_args(args)
        if not (job["title"] or job["company"] or job["url"]):
            return {"content": "Provide at least a job title, company or url to save.", "is_error": True}
        try:
            from agent.job_matcher import score_job
            profile = self._profile().get_profile()
            result = score_job(profile, job)
            job.update({
                "score": result["score"],
                "matched_skills": result["matched_skills"],
                "missing_skills": result["missing_skills"],
                "fit_reasons": result["fit_reasons"],
            })
            saved = self._jobs().add_or_update(job)
        except Exception as exc:
            return {"content": f"Could not save the job: {exc}", "is_error": True}
        head = " @ ".join(x for x in (saved["title"], saved["company"]) if x) or saved["id"]
        return {
            "content": (
                f"Saved to job tracker (score {saved['score']}/100): {head}\n"
                f"Status: {saved['status']}  |  id: {saved['id']}\n"
                "Use job_list to see all tracked jobs, or job_set_status to update this one."
            ),
            "is_error": False,
        }


class JobListTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_list"

    @property
    def description(self) -> str:
        return (
            "List tracked jobs from the local job tracker, ranked by fit score. "
            "Optionally filter by status (new | interested | applied | rejected | "
            "archived) or a minimum score. Read-only. Use when the user asks to see "
            "their saved / tracked jobs or top matches."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter: new|interested|applied|rejected|archived."},
                "min_score": {"type": "number", "description": "Only show jobs scoring at least this."},
                "limit": {"type": "number", "description": "Max jobs to show (default 25)."},
            },
            "required": [],
        }

    def execute(self, status: str = "", min_score: Any = None, limit: Any = 25, **_ignored) -> Dict[str, Any]:
        status = (status or "").strip().lower() or None
        try:
            store = self._jobs()
            jobs = store.list_jobs(
                status=status,
                min_score=_num(min_score),
                limit=int(_num(limit) or 25),
            )
            counts = store.counts()
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}
        except Exception as exc:
            return {"content": f"Could not read the job tracker: {exc}", "is_error": True}

        if not jobs:
            scope = f" with status '{status}'" if status else ""
            return {"content": f"No tracked jobs{scope} yet. Use job_save to add one.",
                    "is_error": False}

        lines = [
            f"Tracked jobs (total {counts['total']}: "
            + ", ".join(f"{s} {counts[s]}" for s in ("new", "interested", "applied", "rejected")
                        if counts[s]) + ")",
            "",
        ]
        for i, j in enumerate(jobs, 1):
            head = " @ ".join(x for x in (j["title"], j["company"]) if x) or "(job)"
            score = f"{j['score']}" if j["score"] is not None else "—"
            lines.append(f"{i}. [{score}/100] {head}  ({j['status']})")
            meta = " | ".join(x for x in (j["location"], j["url"]) if x)
            if meta:
                lines.append(f"     {meta}")
            if j["matched_skills"]:
                lines.append("     skills: " + ", ".join(j["matched_skills"][:8]))
            lines.append(f"     id: {j['id']}")
        return {"content": "\n".join(lines), "is_error": False}


class JobSetStatusTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_set_status"

    @property
    def description(self) -> str:
        return (
            "Update a tracked job's status (new | interested | applied | rejected "
            "| archived) and optionally add a note. Identify the job by its id "
            "(from job_list). Use when the user says they applied to, are "
            "interested in, or want to drop a tracked job."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Job id from job_list."},
                "status": {"type": "string", "description": "new|interested|applied|rejected|archived."},
                "notes": {"type": "string", "description": "Optional note to attach."},
            },
            "required": ["id", "status"],
        }

    def execute(self, id: str = "", status: str = "", notes: Any = None, **_ignored) -> Dict[str, Any]:
        job_id = (id or "").strip()
        status = (status or "").strip().lower()
        if not job_id or not status:
            return {"content": "Provide both the job 'id' and the new 'status'.", "is_error": True}
        try:
            saved = self._jobs().set_status(job_id, status,
                                            notes=(None if notes is None else str(notes)))
        except ValueError as exc:
            return {"content": str(exc), "is_error": True}
        except Exception as exc:
            return {"content": f"Could not update the job: {exc}", "is_error": True}
        head = " @ ".join(x for x in (saved["title"], saved["company"]) if x) or saved["id"]
        return {"content": f"Updated '{head}' → status '{saved['status']}'.", "is_error": False}


class JobSourcesStatusTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_sources_status"

    @property
    def description(self) -> str:
        return (
            "Show which job-discovery sources (Adzuna, Jooble, email alerts) are "
            "enabled and configured, and how to set up any that are missing. "
            "Read-only; reveals no secrets. Use when the user asks why discovery "
            "found nothing, or how to connect Adzuna / Jooble / email alerts."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    def execute(self, **_ignored) -> Dict[str, Any]:
        try:
            from agent import job_sources
            statuses = job_sources.source_status()
        except Exception as exc:
            return {"content": f"Could not read job sources config: {exc}", "is_error": True}
        lines = ["Job discovery sources:", ""]
        for s in statuses:
            if s["configured"] is True:
                state = "configured"
            elif s["configured"] is False:
                state = "NOT configured"
            else:
                state = "needs a connected mailbox"
            flag = "on" if s["enabled"] else "off"
            lines.append(f"- {s['source']}: {state} (enabled: {flag})")
            lines.append(f"    {s['note']}")
        lines += [
            "",
            "API keys are read from environment variables only (never stored in a file).",
            "No job board is scraped; discovery uses official APIs and your own email alerts.",
        ]
        return {"content": "\n".join(lines), "is_error": False}


class JobDiscoverTool(_JobToolBase):
    @property
    def name(self) -> str:
        return "job_discover"

    @property
    def description(self) -> str:
        return (
            "Discover fresh jobs from the configured sources (Adzuna + Jooble "
            "official APIs, and your connected email job-alerts), score each "
            "against your Master Career Profile, de-duplicate, and save them to "
            "the local tracker. Returns the best matches and a per-source report. "
            "Only sends generic search terms (role + location) — never your name "
            "or email. Contacts no job board beyond those official APIs and never "
            "applies to anything. Use when the user asks to find / search for jobs."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Role keywords. Defaults to your profile's target roles."},
                "location": {"type": "string", "description": "Where to search. Defaults to your preferred location."},
                "sources": {"type": "string", "description": "Comma list: adzuna,jooble,email. Default all enabled."},
                "limit": {"type": "number", "description": "Max results per source (default 20)."},
            },
            "required": [],
        }

    def execute(self, query: str = "", location: str = "", sources: str = "",
                limit: Any = 20, **_ignored) -> Dict[str, Any]:
        try:
            from agent import job_sources
            from agent.job_matcher import score_job
            store = self._profile()
            profile = store.get_profile()
        except Exception as exc:
            return {"content": f"Could not start discovery: {exc}", "is_error": True}

        cfg = job_sources.load_config()
        queries = [query.strip()] if query and query.strip() else list(store.target_roles())
        if not queries:
            queries = [q for q in (cfg.get("default_queries") or []) if q]
        if not queries:
            return {
                "content": "No search query and no target roles saved. Tell me what role "
                           "to search for, or add a headline/current title via career_profile_set.",
                "is_error": True,
            }
        if not (location and location.strip()):
            prefs = (profile.get("preferences") or {})
            locs = prefs.get("preferred_locations") or prefs.get("preferred_countries") or []
            location = (locs[0] if locs else cfg.get("default_location", "")) or ""

        source_list = [s.strip().lower() for s in sources.split(",") if s.strip()] or None
        try:
            result = job_sources.discover(
                queries, location, sources=source_list,
                limit_per_source=int(_num(limit) or 20), config=cfg,
            )
        except Exception as exc:
            return {"content": f"Discovery failed: {exc}", "is_error": True}

        raw_jobs = result.get("jobs") or []
        scored: List[Dict[str, Any]] = []
        for job in raw_jobs:
            try:
                s = score_job(profile, job)
                job.update({
                    "score": s["score"], "matched_skills": s["matched_skills"],
                    "missing_skills": s["missing_skills"], "fit_reasons": s["fit_reasons"],
                })
            except Exception:
                pass
            scored.append(job)

        try:
            counts = self._jobs().bulk_add(scored) if scored else {"added": 0, "updated": 0}
        except Exception as exc:
            return {"content": f"Found {len(scored)} jobs but could not save them: {exc}",
                    "is_error": True}

        lines = [
            f"Discovery complete for: {', '.join(queries)}"
            + (f"  (location: {location})" if location else ""),
            f"Saved: {counts['added']} new, {counts['updated']} updated.",
            "",
            "Per source:",
        ]
        for name, rep in (result.get("sources") or {}).items():
            extra = f" — {rep['error']}" if rep.get("error") else ""
            lines.append(f"  • {name}: {rep.get('status')} ({rep.get('count', 0)}){extra}")

        top = sorted(scored, key=lambda j: (j.get("score") or 0), reverse=True)[:8]
        if top:
            lines += ["", "Top matches:"]
            for j in top:
                head = " @ ".join(x for x in (j.get("title", ""), j.get("company", "")) if x) or "(job)"
                lines.append(f"  [{j.get('score', 0)}/100] {head}"
                             + (f"  — {j['location']}" if j.get("location") else ""))
        else:
            lines += ["", "No jobs found. Use job_sources_status to check source setup."]
        lines.append("")
        lines.append("Use job_list to review all tracked jobs. No applications were submitted.")
        return {"content": "\n".join(lines), "is_error": False}

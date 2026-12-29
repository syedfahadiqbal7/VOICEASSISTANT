# Career Workspace — Phase 6: job-search analytics

`career_insights` is a read-only, deterministic tool that turns the encrypted job
store and the Master Career Profile into honest analytics. Builders live in
`agent/career_insights.py` (pure + `job_matcher`); the tool is
`tools/career_insights_tools.py`, registered and auto-approved in `plan_executor`.

It reports three things:

- **Application funnel** — counts by the job store's real lifecycle
  (`new → interested → applied`, plus `rejected`/`archived`), with engaged and
  applied rates. Interview/offer stages live in the Excel tracker, not here, so the
  funnel reports only what the store actually knows.
- **Skills gap** — re-scores each active role against the profile and aggregates the
  skills most often **missing**, plus the user's recurring strengths. Computed, never
  invented; rejected/archived roles are excluded.
- **Pipeline snapshot** — total tracked, average match, sources, top matches (≥75%),
  and the user's own `target_job_days` (no fabricated timeline — there is no stored
  search start date).

Plus honest suggestions (e.g. nothing applied yet, top gaps to consider).

**Routing** (deterministic, no LLM): "career insights / analytics / dashboard",
"skills gap", "application funnel", "job search progress" → `career_insights`.
Unrelated "progress" phrases are not hijacked.

**Tests** — `tests/test_career_insights.py`: funnel counts/rates, skills-gap
structure (terminal roles excluded), snapshot (avg/sources/strong-matches/target),
build+render sections, the empty pipeline, the read-only tool, and routing.

# Career Workspace — Phase 2 (job discovery + matching)

Phase 2 adds **job matching/scoring** and a **local job tracker**. This first
increment is the **foundation**: the encrypted job store, the deterministic
matching engine, and the host-side tools to score, save, list and update jobs.
It needs **no API keys** and contacts **no job board** — discovery *sources*
(Adzuna / Jooble APIs and email job-alerts) come in the next increment.

See Phase 1 in [`CAREER_PHASE1.md`](CAREER_PHASE1.md). Key ground rules carry
over: everything is read-only toward the outside world, nothing is scraped, and
no application is ever submitted without explicit per-application approval.

## Components

### 1. Job store — `agent/job_store.py` (`JobStore`)
- Encrypted store of discovered / tracked jobs at `history/jobs.json`
  (AES-256-GCM, atomic writes, OS file lock — same spine as the career profile).
- Each job: `id` (stable dedup hash of source + id/url/title+company), `source`,
  `title`, `company`, `location`, `url`, `description`, salary fields, cached
  `score` / `matched_skills` / `missing_skills` / `fit_reasons`, a user-owned
  `status` (new | interested | applied | rejected | archived) and `notes`.
- `add_or_update` / `bulk_add` **deduplicate** and **preserve the user's status
  and notes** across re-discovery (an `applied` job is never reset to `new`).
- Job text is external public posting content, so it is length-bounded but **not**
  secret-screened (that redaction is for user-authored profile fields). The store
  holds no credentials and has no apply/submit path.

### 2. Matching engine — `agent/job_matcher.py` (`score_job`)
- **Pure, deterministic, explainable** — no network, no I/O.
- Scores a job (title / description / location / salary) against the Master
  Career Profile on five components: **skills** (your real saved skills found in
  the posting), **title** overlap, **seniority** fit (vs `years_experience`),
  **location** fit (preferred locations / remote / relocate), and **salary** fit
  (per-region expectations). Components with no data are excluded from the
  denominator, so missing information neither helps nor unfairly hurts.
- **Honest:** `matched_skills` are only skills you actually have; `missing_skills`
  are only role keywords the posting truly emphasises that your profile lacks —
  surfaced as gaps, **never** added to your profile. `fit_reasons` and `concerns`
  explain every score.

### 3. Tools — `tools/job_tools.py`
- `job_score` — **read-only**: score a pasted job and explain the fit. Zero setup.
- `job_save` — **mutating** (gated): score and save a job to the local tracker.
- `job_list` — **read-only**: list tracked jobs ranked by fit, filter by status /
  min score.
- `job_set_status` — **mutating** (gated): update a tracked job's status / notes.

Registered in `tool_registry._register_default_tools`. `job_save` /
`job_set_status` are marked mutating in `plan_executor` and given clear approval
text in `conversation_manager._build_display_text`; `job_score` / `job_list` are
read-only auto-approved in plans.

## How to use
1. Score a posting: paste a JD and ask "is this a good fit?" → `job_score`.
2. Track it: "save this job" → `job_save` (approve at the gate) → appears in
   `job_list`, ranked by fit.
3. Update it: "mark the architect role as applied" → `job_set_status`.

## Tests
- `tests/test_job_discovery.py` — matcher (strong fit, empty profile, salary /
  location / seniority concerns, honest gap keywords, determinism, component
  renormalisation), store (dedup, status preservation, encryption at rest,
  filters / counts, bulk add), and tools (registration, read-only scoring,
  save→list, status update, dedup, validation).

## Next (not yet built)
- **Discovery sources** (`agent/job_sources.py`): Adzuna + Jooble via their
  official APIs — **key-gated / opt-in**, keys from environment variables only
  (non-secret config in a git-ignored `history/job_sources.json`); plus an
  **email job-alert** source that parses alert emails via the read-only mail
  reader (extended for a bounded, strictly read-only full-body fetch). A
  `job_discover` tool will pull from the enabled sources, score, dedup and store.
- Then: application tracking automation, Excel tracker auto-sync, interview prep.

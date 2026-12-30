# Career Workspace — Phase 2 (job discovery + matching)

Phase 2 adds **job matching/scoring**, a **local job tracker**, and **job
discovery** from official APIs and your own email alerts. The foundation
(store + matcher + tracking tools) needs no keys; the discovery sources are
**opt-in / key-gated** and never scrape.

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

### 4. Discovery sources — `agent/job_sources.py`
- **Adzuna** and **Jooble** via their **official JSON APIs** (no scraping). API
  keys are read from **environment variables only** — never from a file:
  `VOICEASSISTANT_ADZUNA_APP_ID` + `VOICEASSISTANT_ADZUNA_APP_KEY`,
  `VOICEASSISTANT_JOOBLE_API_KEY`. Non-secret config (enabled flags, Adzuna
  country, default query/location) lives in the git-ignored
  `history/job_sources.json`; any key-looking field there is ignored with a
  warning.
- **email** — parses job-alert emails from a connected Gmail/Outlook via the
  read-only mail reader, extended with a bounded, strictly read-only full-body
  fetch (`email_reader.fetch_message_bodies`). `parse_job_alert` is a pure,
  conservative HTML/text parser: it only emits an entry when a job-looking link
  pairs with a plausible title, strips tracking params when de-duplicating, and
  never invents a company/location it cannot read.
- Only generic search terms (role + location) are sent — never your name or
  email. A source that is disabled, unconfigured, or has no mailbox is reported,
  not treated as an error, so discovery degrades gracefully.

### 5. Discovery tools (added to `tools/job_tools.py`)
- `job_discover` — **mutating** (gated): run the enabled sources, score each hit
  against your profile, dedup, and save to the tracker; returns the best matches
  and a per-source report. Defaults the query to your profile's target roles and
  the location to your preferred location.
- `job_sources_status` — **read-only**: show which sources are configured /
  enabled and how to set up the rest (reveals no secrets).

### 6. Excel tracker sync — `tools/job_tracker_sync.py` (`job_tracker_sync`)
- **Mutating** (gated): writes jobs from the store into the **Job Applications**
  sheet of the ForJob tracker workbook (`forjob_tracker` plugin's output).
- **Append-only, never clobber.** Adds rows only for jobs not already present
  (matched by Job ID or Original Job URL); rows you edited by hand (status,
  notes, interview stages) are never touched. Re-syncing is idempotent.
- **Preserves the workbook** — Dashboard formulas, dropdown validations and the
  status/country charts survive the round-trip (a test asserts chart count is
  unchanged). Maps store status → the sheet's Status dropdown values
  (new→Discovered, interested→Shortlisted, applied→Applied, rejected→Rejected,
  archived→Withdrawn) and fills Country/Work Mode/Score best-effort.
- Refuses if the tracker does not exist (run `forjob_create_tracker` first) —
  it never creates a chart-less copy. Output confined to your home folder.

The seven tools are registered in `tool_registry._register_default_tools`.
`job_save` / `job_set_status` / `job_discover` / `job_tracker_sync` are marked
mutating in `plan_executor` with clear approval text in
`conversation_manager._build_display_text`; `job_score` / `job_list` /
`job_sources_status` are read-only auto-approved in plans.

### 7. Recurring discovery automation — `job_search_mon_thu`
- **Opt-in, runs Monday & Thursday** while the desktop app is open. Defined in
  `agent/job_discovery_automation.py`; settings (`job_discovery_enabled` +
  `job_discovery_time`) auto-register in `user_profile` like the other
  automations and default **disabled**.
- **What it does on each run** (`ConversationManager._run_job_discovery_automation`):
  discovers from the configured read-only sources (Adzuna/Jooble + email alerts),
  scores every hit against the Master Career Profile, saves the matches to the
  encrypted job store (dedup = idempotent re-runs), then reports the count and
  top matches in the transcript. The shared `job_sources.discover_and_store`
  helper is used by both this handler and the `job_discover` tool.
- **It never writes the Excel tracker.** File writes are never auto-approved on a
  schedule (CLAUDE.md), so the workbook sync stays a manual, gated action — the
  run's report ends with "say *sync jobs to tracker*" so you trigger
  `job_tracker_sync` yourself when you want.
- **Enable gate** (`sync_profile_automations`): needs master personal-automations
  consent, an IANA timezone, `career.target_roles` + `career.preferred_locations`
  in the user profile, and at least one usable source
  (`job_sources.any_source_available`: an Adzuna/Jooble key **or** a connected
  mailbox) — otherwise it reports an honest blocker and stays off. The catalog's
  `job_search_mon_thu` entry no longer lists a `job_sources` integration (there is
  no such connector); source availability is checked here at enable time instead.
- Toggle it from the Automations catalog UI, or `set_job_discovery_enabled(...)` /
  `set_local_automation_enabled("job_search_mon_thu", ...)`.

## How to use
1. Score a posting: paste a JD and ask "is this a good fit?" → `job_score`.
2. Find jobs: "find me solution architect jobs in Dubai" → `job_discover`
   (approve at the gate) → scored, deduped and saved.
3. Check setup: "why did discovery find nothing?" → `job_sources_status`.
4. Track by hand: "save this job" → `job_save` → appears in `job_list`.
5. Update: "mark the architect role as applied" → `job_set_status`.
6. Sync to Excel: "add my jobs to the ForJob tracker" → `job_tracker_sync`
   (create the tracker first with `forjob_create_tracker`).
7. Automate discovery: enable **Job discovery (Mon & Thu)** in the Automations
   catalog → each Monday/Thursday it discovers, scores and saves matches and
   reports them (Excel sync stays step 6, by hand).

## Setup (discovery sources, optional)
Discovery works with zero setup for email alerts (needs a connected mailbox);
Adzuna and Jooble need free API keys set as environment variables:
```powershell
setx VOICEASSISTANT_ADZUNA_APP_ID   "your-app-id"
setx VOICEASSISTANT_ADZUNA_APP_KEY  "your-app-key"
setx VOICEASSISTANT_JOOBLE_API_KEY  "your-key"
```
Keys are never written to disk or committed. Adzuna has no UAE endpoint — set
`history/job_sources.json` `adzuna.country` to a supported country (e.g. `gb`,
`us`), or rely on Jooble + email for local roles.

## Tests
- `tests/test_job_discovery.py` — matcher (strong fit, empty profile, salary /
  location / seniority concerns, honest gap keywords, determinism, component
  renormalisation), store (dedup, status preservation, encryption at rest,
  filters / counts, bulk add), and foundation tools.
- `tests/test_job_sources.py` — config defaults + secret-field stripping, env-
  based source status, Adzuna / Jooble normalization and key gating (HTTP
  mocked), email-alert HTML/text parsing (dedup, tracking-param stripping,
  non-job-link rejection), the read-only Gmail body fetch, `discover`
  orchestration (unconfigured / disabled / aggregate), and the `job_discover` /
  `job_sources_status` tools.
- `tests/test_job_tracker_sync.py` — against a real tracker built by the plugin:
  append + preserve charts/dropdowns, idempotent re-sync, no clobbering of manual
  edits, missing-tracker and out-of-home-path errors, and status-map validity.
- `tests/test_job_discovery_automation.py` — settings registration/validation,
  the catalog integration fix, `any_source_available`, the shared
  `discover_and_store` helper (score + save + idempotent), schedule enable/disable
  + blockers (no source / missing career fields), and the scheduled handler
  (reports, speaks, and never writes the Excel tracker) + prompt routing.

## Next
- Interview prep + recruiter-email triage/draft/send and the recurring recruiter
  scan are built in **Phase 3** — see `docs/CAREER_PHASE3.md`.

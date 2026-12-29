# Career Workspace — Phase 1

Phase 1 of the Career Management system: **Master Career Profile**, **CV audit**,
**GitHub project analysis**, and the **ForJob Excel tracker upgrade**. No external
API accounts or keys are required for anything in this phase.

> Scope note: automated job discovery (LinkedIn/Indeed/boards), application
> submission, and recruitment-email automation are **later phases**. See the
> assessment in the conversation / `MASTER_IMPLEMENTATION_PLAN` for why LinkedIn
> job-search and Easy-Apply cannot be automated via official APIs.

## Components

### 1. Master Career Profile — `agent/career_profile.py`
A dedicated, **encrypted** (AES-256-GCM, DPAPI-protected like the rest of
`history/`) store for verified career truth: personal info/headline, summary,
current role, years of experience, skills (technical/architecture/leadership/
tools), work history, projects, certifications, education, and job preferences
(preferred countries/locations, employment types, work mode, expected salary,
visa status, work authorization, relocation, notice period).

Security:
- Separate from `agent/user_profile.py` (which stays lightweight preferences only).
- Every free-text value is screened with `redact_text`; anything that looks like
  a secret, token, or a long ID/card number (passport, Emirates ID) is **rejected**.
- Never stores passwords, OAuth tokens, or ID/passport/card numbers.
- Bounded sizes, strict schema, unknown keys rejected, fails closed.

### 2. Profile tools — `tools/career_profile_tools.py`
- `career_profile_show` — read-only; prints the profile plus a completeness report
  (which fields are still missing, so the assistant knows what to ask).
- `career_profile_set` — merges user-verified fields into the profile. Mutating, so
  it passes the normal security-gate approval. Instructed to **never invent or
  exaggerate** qualifications, experience, salary, visa or authorization.

Both are **host-side** (in-process) because the profile lives in the encrypted
store that sandboxed plugins cannot reach — same reason as `read_inbox`.

### 3. CV audit — `tools/cv_audit.py` (`cv_audit`)
Reads a local CV (`.docx` / `.pdf` / `.txt` / `.md`) and returns an honest audit:
- ATS keyword coverage against Solution-Architect/.NET and banking/payments packs,
  **and** against the user's own saved profile skills.
- Structure checks (summary, experience, skills, education, projects, certs,
  contact email/phone).
- Quality signals (quantified results, strong action verbs, weak phrasing,
  first-person pronouns, length).
- Senior/architect readiness (architecture + leadership signals).

It never rewrites or invents content — it reports what is present and missing.

### 4. GitHub analysis — `tools/github_analyzer.py` (`github_analyze`)
For a GitHub user, deep-analyzes top repos and **verifies** technology from real
evidence rather than trusting the README:
- Languages by bytes (GitHub API).
- Tech detected from actual files (.NET/C#, Docker, Python, SQL, CI/CD, tests…).
- **Flags README claims (RAG, LLM, microservices, Kubernetes) with no code
  evidence**, per the requirement not to claim a feature just because a README
  mentions it.

Public data needs no token. Set `GITHUB_TOKEN` to raise rate limits / reach
private repos; the token value is never printed.

### 5. ForJob tracker upgrade — `plugins/forjob_tracker.py` (`forjob_create_tracker`)
- Added the **Company & Salary Research** sheet (Sheet 5).
- Dashboard is now **live**: metric cells use `COUNTIF`/`AVERAGE` formulas over the
  Job Applications sheet, plus a **status bar chart** and **country pie chart** that
  update as the tracker fills.
- The plugin manifest checksum was regenerated so it still passes verification.

## How to use

1. Populate the profile (from your real CV — the assistant extracts, you confirm):
   it uses `career_profile_set`; you approve at the security gate.
2. Audit a CV: ask to "audit my CV at <path>" → `cv_audit`.
3. Analyze GitHub: "analyze my GitHub <username/url>" → `github_analyze`.
4. Build the tracker: "create the ForJob tracker" → `forjob_create_tracker`
   (writes to `Desktop/ForJob/Tracker/ForJob_Master_Job_Tracker.xlsx`).

## Tests
- `tests/test_career_profile.py` — store validation, encryption, secret rejection.
- `tests/test_career_tools.py` — profile tools, cv_audit, github_analyze (network
  mocked), registration.
- `tests/test_forjob_tracker_upgrade.py` — all sheets, live formulas, charts, and
  manifest-checksum integrity.

## Next (not in Phase 1)
- CV generation deliverables (master PDF/Word, ATS-plain, tailored, LinkedIn
  headline/About) using the resume/docx/pdf skills, once the profile holds the
  user's real data.
- Phase 2: job discovery (email-alert parsing first; optional Adzuna/Jooble APIs)
  + matching/scoring engine.

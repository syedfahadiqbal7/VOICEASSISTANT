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

### 6. CV generator — `tools/cv_generator.py` (`cv_generate`)
- Builds an **ATS-friendly CV** from the saved Master Career Profile in three
  outputs: **Word (`.docx`)**, **PDF** (reportlab), and a **LinkedIn headline +
  About** text file.
- **Never invents data.** Every line comes from the user's own saved profile. If
  the profile has no name, or no summary/experience/current-role/skills, the tool
  **refuses** and lists what to add via `career_profile_set` — it does not emit a
  placeholder CV.
- `target_role` (`solution_architect_net` | `banking_payments`) only **reorders
  the skills the user already has** so the most relevant appear first; it never
  adds new skills.
- The profile deliberately never stores email/phone. Pass `email` / `phone` as
  call-only arguments to include them in the header; they are used for that one
  file and are **not persisted** anywhere.
- Mutating (writes files): it passes through the normal **security gate** before
  writing, and output is **confined to the user's home folder** (default
  `Desktop/ForJob/CV/`). Registered as mutating in `plan_executor` and given a
  clear approval message in `conversation_manager._build_display_text`.

## How to use

1. Populate the profile (from your real CV — the assistant extracts, you confirm):
   it uses `career_profile_set`; you approve at the security gate.
2. Audit a CV: ask to "audit my CV at <path>" → `cv_audit`.
3. Analyze GitHub: "analyze my GitHub <username/url>" → `github_analyze`.
4. Build the tracker: "create the ForJob tracker" → `forjob_create_tracker`
   (writes to `Desktop/ForJob/Tracker/ForJob_Master_Job_Tracker.xlsx`).
5. Generate a CV: "create my CV" / "build my resume and LinkedIn About" →
   `cv_generate` (writes to `Desktop/ForJob/CV/`; approve at the security gate).
   Add `email`/`phone` to the request to include contact details.

## Tests
- `tests/test_career_profile.py` — store validation, encryption, secret rejection.
- `tests/test_career_tools.py` — profile tools, cv_audit, github_analyze (network
  mocked), registration.
- `tests/test_forjob_tracker_upgrade.py` — all sheets, live formulas, charts, and
  manifest-checksum integrity.
- `tests/test_cv_generator.py` — refuses to fabricate on an empty profile, builds
  real `.docx`/`.pdf`/LinkedIn files, never adds skills the user lacks, honours
  format selection, validates email, and confines output to the home folder.

## Next (not yet built)
- Phase 2: job discovery (email-alert parsing first; optional Adzuna/Jooble APIs)
  + matching/scoring engine.
- Application automation (always explicit per-application approval; never scrapes
  LinkedIn/Indeed) and interview/email automation.

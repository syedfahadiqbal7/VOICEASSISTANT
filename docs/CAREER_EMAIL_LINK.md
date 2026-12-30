# Career Workspace — Email ↔ tracker linking

`email_job_link` is a read-only tool that correlates recent recruiter emails with
the local job store by company and **suggests** status updates. It changes nothing:
no mail is sent, the job store and Excel tracker are never written, and no status
changes automatically. Suggestions are applied only when the user runs the gated
`job_set_status` command the report prints.

- Builders: `agent/email_job_link.py` (pure, stdlib) — `_norm_company` (lower-cases,
  strips punctuation and company suffixes like Ltd/Inc/GmbH), `_companies_match`
  (equality or a ≥4-char substring, to avoid matching on a generic token),
  `link_emails_to_jobs`, `build_link_report`, `render_link_report`.
- Tool: `tools/email_link_tools.py` — reads recent mail (bounded, read-only, via
  `email_reader`), classifies it (`recruiter_mail.triage`), links each message to a
  tracked job, and reports.

## What it reports

- **Matched** — emails about jobs you already track: the job id/title/current status
  and a suggested status based on the email category.
- **New** — recruiter emails from companies not yet in the tracker, with a hint to
  run `discover jobs` or `job_save`.
- Count of emails with no clear company to match.

### Category → suggested status

The job store's lifecycle is `new → interested → applied → rejected → archived`;
interview and offer stages live in the Excel tracker, so:

| Email category       | Suggested status |
|----------------------|------------------|
| interview_invite     | applied          |
| offer                | applied          |
| assessment           | applied          |
| recruiter_outreach   | interested       |
| rejection            | rejected         |
| status_update/other  | (none)           |

No command is suggested when the job is already at that status or is terminal
(rejected/archived). Interview/offer matches also remind the user to update the
Excel tracker's Interview/Offer columns by hand.

## Routing & UI

- Deterministic routing (`outcome_compiler`, no LLM): "link/match/connect …
  emails/recruiter … jobs/tracker/applications" → `email_job_link`, checked **before**
  recruiter triage so a link request doesn't fall through to triage.
- Career workspace panel: a "🔗 Link emails to tracker" button (runs immediately,
  read-only).

## Tests — `tests/test_email_job_link.py`

Company normalization/matching; matched → suggested command; no command when status
is already set or terminal; rejection/outreach commands; new-company dedup and
unresolved count; render sections; the tool's no-provider path and an end-to-end
fetch→triage→link path (monkeypatched mailbox); and link-vs-triage routing.

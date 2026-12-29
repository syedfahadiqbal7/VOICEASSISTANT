# Career Workspace — Phase 3 (interview prep + recruiter email)

Phase 3 adds **interview preparation**, **recruiter-email triage with draft
replies**, an **approval-gated email send**, and a **recurring recruiter scan**.

Design principles carried over: honest (never invents experience or email
content), host-side (OAuth tokens never reach a plugin), and **nothing is sent
without the user's explicit, per-email approval**. Scheduled automations never
send — they only draft.

## Components

### 1. Interview prep — `tools/interview_tools.py` (`interview_prep`)
- **Read-only, deterministic.** Builds a tailored prep pack from the Master
  Career Profile (and optionally a saved job via `job_id`, or a pasted role):
  likely questions (behavioural + architecture/leadership when the profile shows
  them + role-specific from the `cv_audit` keyword packs), talking points drawn
  only from the candidate's **real** experience/projects, honest gaps (from the
  `job_matcher` score when a job is given), questions to ask, and a company
  checklist.
- Pure functions `build_interview_prep` / `render_interview_prep` are unit-tested;
  refuses when the profile has no experience/projects and no job description.

### 2. Recruiter mail core — `agent/recruiter_mail.py`
- Pure, stdlib-only. `classify` (offer / rejection / interview_invite /
  assessment / recruiter_outreach / status_update / other, priority order),
  `extract_fields` (recruiter name/email, company from the sender domain, role),
  and `build_draft` / `triage`.
- **Security:** mail is untrusted; the module only keyword-matches and copies a
  few sanitized fields. The reply recipient is parsed **only from the From
  header**, never from body text — a "reply to <other address>" line in the body
  can't redirect a draft. Every copied field is CR/LF-stripped and length-capped,
  so nothing can inject extra headers into a subject or recipient.
- **Drafts are templates, not model output** — a recruiter reply is a real
  outbound message, so it never contains invented availability, salary or
  commitments; specifics are left as `[placeholders]` for the user.

### 3. Recruiter triage — `tools/recruiter_tools.py` (`recruiter_triage`)
- **Read-only.** Reads recent mail bodies (bounded) from the connected mailbox,
  runs `recruiter_mail.triage`, and reports each recruiter/interview/offer email
  with a draft reply. It never sends; it points the user to `email_send`.

### 4. Email send — `agent/email_sender.py` + `tools/email_tools.py` (`email_send`)
- **Mutating and gated.** `email_send` sends ONE plain-text reply to one
  recipient and routes through the host security gate every time (the approval
  dialog shows the recipient, subject and a body preview — see
  `conversation_manager._build_display_text`). It is in `plan_executor`'s
  `mutating_tools` and is **never** auto-approved (not in `READ_ONLY_AUTO_TOOLS`),
  so it never runs unattended on a schedule.
- **Opt-in WRITE scope.** Sending needs `gmail.send` / `Mail.Send`, which the app
  does **not** request by default. Set `VOICEASSISTANT_EMAIL_ENABLE_SEND=1` and
  reconnect the mailbox (`connect email google` / `... microsoft`) to grant send
  permission; `email_integration_config.requested_scopes` adds the scope only
  then, and the registry allow-lists it as the `email_send` capability.
  `email_sender.send_capable_provider` returns a provider only when the
  connection actually holds the scope, so an un-upgraded connection fails with a
  clear "reconnect with send permission" message instead of a raw 403.
- No bulk send, no attachments, no HTML, no other mailbox mutation.

### 5. Recurring recruiter scan — `recruiter_mail_scan` automation
- Opt-in, runs **Mon/Wed/Fri** while the app is open (defined as a second
  `EmailAutomation` in `agent/email_briefing.py`, so its settings
  `recruiter_scan_enabled` / `recruiter_scan_time`, schedule reconciliation,
  readiness and the Automations-catalog UI entry all come from the existing
  email-automation machinery). Catalog id: `recruiter_mail_scan`.
- Handler `ConversationManager._run_recruiter_scan`: read-only triage of the last
  7 days, reports the actionable emails and flags that drafts are ready. It
  **never sends** — sending stays a separate, approved `email_send`.
- Enable gate: master consent + a connected mailbox + timezone.

## How to use
1. Prep for an interview: "prep me for the architect interview" or
   `interview_prep(job_id=...)` → a tailored prep pack.
2. Triage recruiters: "triage my recruiter emails" → `recruiter_triage` lists
   them with draft replies.
3. Send a reply (opt-in): review a draft, then approve `email_send` at the gate.
4. Automate: enable **Recruiter email scan** in the Automations catalog for a
   Mon/Wed/Fri read-only scan that drafts replies (you still send by hand).

## Enabling send (one-time)
```powershell
setx VOICEASSISTANT_EMAIL_ENABLE_SEND 1
```
Then reconnect your mailbox so it re-consents with send permission. Your OAuth app
(Google Cloud / Azure) must also allow the `gmail.send` / `Mail.Send` scope. Until
then, triage and drafting work fully; only sending is unavailable.

## Tests — `tests/test_career_phase3.py`
Interview prep tailoring + guard; recruiter classification, address/field
extraction, generic-domain handling, header-safe signed drafts, triage dropping
non-career mail and **ignoring a body-supplied reply address**; the Gmail/Graph
sender (payload shape, bad recipient, auth-error message), send-scope gating and
opt-in `requested_scopes`; the `email_send` tool (no-send-provider, success,
validation); and the recurring scan (registration/settings, handler reports &
never sends, prompt routing, gate display text).

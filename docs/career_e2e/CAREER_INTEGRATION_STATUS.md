# CAREER_INTEGRATION_STATUS

**Real vs mocked vs blocked integration status (2026-12-30).**

This separates what was verified against a **live external service** from what was
verified with **deterministic test data / mock input**, and what is **blocked** by
missing configuration or **not built**. Nothing mocked is reported as live.

## Integration matrix

| Integration | Direction | Status | How verified |
|---|---|---|---|
| **Gmail / Graph inbox** | Read-only | ✅ **REAL** | `S10-03` live read-only fetch from the connected mailbox (OAuth token in encrypted `history/integrations.json`). Classification/triage logic (`S10-01/02`) verified on crafted emails. |
| **GitHub project analyzer** | Read-only | ✅ **REAL** | `S3-01` live `api.github.com` analysis of a public account; `S3-02` graceful handling of a missing account. Unauthenticated (60 req/hr rate limit). |
| **Excel tracker (openpyxl)** | Local file | ✅ **REAL (local)** | `S9-01/02/03` generate 6-sheet workbook, idempotent job sync, charts preserved. |
| **Encrypted stores (Career profile, Job store)** | Local, AES-256-GCM | ✅ **REAL (local)** | `S1-01/02` CRUD + persistence across re-open; `SEC-05` filename-binding tamper check. |
| **Adzuna API** | Read-only | ⛔ **BLOCKED** | `VOICEASSISTANT_ADZUNA_APP_ID` / `_APP_KEY` not set. Code path exists; no live call possible. |
| **Jooble API** | Read-only | ⛔ **BLOCKED** | `VOICEASSISTANT_JOOBLE_API_KEY` not set. |
| **Email job-alert parsing** | Read-only | ✅ PASS (mock) | `S5-01` deterministic parser on a crafted LinkedIn/Indeed-style alert. Live path depends on the real mailbox (which is connected). |
| **Email send (reply/apply)** | Write | ⛔ **OFF by design** | `SEC-04` confirms `send_enabled()` is `False`. Opt-in only (`VOICEASSISTANT_EMAIL_ENABLE_SEND=1` + send scope). **No send occurred.** |
| **LinkedIn (auth/jobs/Easy Apply)** | — | ⬜ **NOT BUILT** | No provider in `integration_registry`; no seeker API; scraping excluded. |
| **Application submission (portals)** | Write | ⬜ **NOT BUILT** | No auto-submit path anywhere; preparation only. |

## Live calls actually made during this test

- **Gmail:** 1 read-only message fetch (≤5 messages, last 30 days). No message
  sent, deleted, or modified.
- **GitHub:** 2 read-only API reads (one valid account, one missing). No repo
  modified.
- **No** financial action, no external form submission, no email send, no
  LinkedIn activity.

## Data-flow integration (internal, test data)

| Chain | Status |
|---|---|
| Profile → Matcher → Job store → Excel tracker (`INT-01`) | ✅ PASS (test data) |
| Gmail triage → email↔job link (`INT-02`) | ✅ PASS (test data) |
| Job store → Analytics funnel/gaps/snapshot (`INT-03`) | ✅ PASS (test data) |
| Profile ↔ Resume builder (`S2-01/02`) | ✅ PASS (test data) |
| Resume ↔ GitHub analyzer (`S3`) | ✅ REAL (read-only) |

## What the user must do to light up the BLOCKED paths

1. **Adzuna/Jooble live search:** set `VOICEASSISTANT_ADZUNA_APP_ID`,
   `VOICEASSISTANT_ADZUNA_APP_KEY`, and/or `VOICEASSISTANT_JOOBLE_API_KEY`
   (env vars only — never commit keys).
2. **Email send (optional, off by default):** set
   `VOICEASSISTANT_EMAIL_ENABLE_SEND=1`, reconnect the mailbox with the send
   scope, then approve each send at the gate.

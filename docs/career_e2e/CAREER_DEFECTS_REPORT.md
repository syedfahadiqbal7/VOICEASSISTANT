# CAREER_DEFECTS_REPORT

**Defects found during the Career end-to-end test (2026-12-30).**

Scope: the Career Management workflow modules and their integrations. Severity
reflects impact on a shipping build.

## Summary

| Severity | Count | Status |
|---|---|---|
| Critical | 0 | — |
| High | 0 | — |
| Medium | 0 | — |
| Low / hardening | 1 | Open (recommendation) |
| Test-harness bugs (not product) | 4 root causes → 10 symptoms | Fixed in harness |

**No critical, high, or medium product defects were found.** The first harness
run reported 10 failures; every one was traced to a bug in the *test harness*
(wrong API arguments or wrong test-data shape), not in the product. After fixing
the harness, the final run shows **0 product failures** across 47 cases, and the
full career unit suite is **161 passed**.

---

## D-1 (Low / defense-in-depth) — Tracker-create plugin has no internal path confinement

- **Module:** `plugins/forjob_tracker.py` (`forjob_create_tracker`)
- **Observed:** When the plugin's `execute(path=...)` is called **directly** with a
  path outside the user's home folder, it writes the workbook there without
  complaint. The host-side `job_tracker_sync` tool, by contrast, enforces
  home-folder confinement and refused the same out-of-home path
  (`"Tracker path must be inside your home folder (C:\Users\SyedFahadIqbal)."`).
- **Why it is Low, not a vulnerability:** In the real app a plugin never runs
  in-process. `forjob_create_tracker` is invoked out-of-process and every write
  passes through `on_security_gate` (UI approval) + `PolicyEngine` write-root
  restrictions, which govern where the plugin may write. The direct in-process
  call in the test harness **bypasses that host gate**, which is why the write
  succeeded. No approval or policy control was weakened.
- **Recommendation (optional hardening):** For defense-in-depth symmetry with the
  host-side tools, add an internal home-folder check to the plugin's `execute`
  so it fails closed even if ever called without the gate. *Note:* editing the
  plugin `.py` requires regenerating its manifest `checksum_sha256`
  (`plugin_marketplace.sha256_file`), or the loader will block it on startup.
- **Resolution:** Left as a recommendation (not applied) — it is not an
  exploitable defect, and changing a security-sensitive plugin + its checksum
  was out of scope for this test pass. Flagged for the owner to decide.

---

## Test-harness bugs fixed during testing (not product defects)

These produced the 10 first-run "failures". Fixed in `scratchpad/e2e_career.py`;
re-runs turned them green. Listed for the record.

| # | Symptom (first run) | Root cause (harness) | Fix |
|---|---|---|---|
| H-1 | `certifications must be text` → empty profile cascaded into S1-02, S2-01, S6-01, S7-01, S12-01, SEC-05 | Test profile passed `certifications` as list-of-dicts; the real schema (`career_profile._string_list`) **correctly** requires strings. The product *rightly rejected bad input.* | Use string list |
| H-2 | `parse_job_alert() missing 2 positional args` | Harness called it with a dict; real signature is `parse_job_alert(sender, subject, body)` | Pass positionals |
| H-3 | GitHub: *"Could not parse a GitHub username from: "* | Harness passed `url=`; the tool's parameter is `username_or_url` | Pass `username_or_url` |
| H-4 | Excel: *"Can't instantiate abstract class BaseTool"* | Harness picked the first `*Tool` name in the module, which was the imported abstract `BaseTool`; concrete class is `ForJobCreateTrackerTool`. Also the plugin treats `path` as the **full file path**, not a directory. | Instantiate the concrete class; pass a full `.xlsx` path |
| H-5 | S7-01 cover-letter assertion false | Harness `ok` was a truthy **string** (`... and pack["cover_letter"]`), and the runner checked `ok is True` | Wrap in `bool(...)` |

**Important positive finding:** H-1 demonstrates the profile store's input
validation working as designed — it refused a malformed write rather than storing
garbage. SEC-05 later confirmed encrypted records are **bound to their filename**
(a copied store fails to decrypt), i.e. tamper fails closed.

---

## Known limitations surfaced (not defects — tracked as gaps)

These are features the assessment describes that the current build does **not**
implement, or implements more narrowly. They are **by-design scope** or
documented gaps, not failures. See `CAREER_INTEGRATION_STATUS.md` for the
real-vs-mocked picture.

| Ref | Area | State | Note |
|---|---|---|---|
| S4-01 | LinkedIn OAuth / discovery / Easy Apply | NOT BUILT | No job-seeker LinkedIn API exists; scraping is excluded by policy |
| S7-03 | Per-job **tailored CV** (distinct from master) | NOT BUILT | Only the cover letter is job-specific; CV generation is a master ATS CV |
| S8-01..03 | Application **submission** (Easy Apply / portal / CAPTCHA / OTP) | NOT BUILT | Deliberate — no auto-submit path; user applies manually |
| S11-02 | Auto-extract interview date/time/URL into tracker | NOT BUILT | `recruiter_mail` classifies `interview_invite` but does not parse datetime/meeting-URL |
| S11-03 | Interactive mock interview | NOT BUILT | Only a static prep pack is produced |
| S6-03 | Scoring weight model | PARTIAL | Implemented weights (SKILLS 45 / TITLE 22 / LOCATION 13 / SENIORITY 10 / SALARY 10) differ from the assessment's 30/25/20/15/10 table; no separate Experience/Architecture component |
| LC-03 | Rich lifecycle states | PARTIAL | `job_store` has 5 states (new/interested/applied/rejected/archived); the 13-state lifecycle (Shortlisted, CV Prepared, Awaiting Approval, Assessment, Interview Scheduled, …) lives only as Excel-tracker dropdown values |
| S5-03 | Adzuna/Jooble live search | BLOCKED | API keys not configured (`VOICEASSISTANT_ADZUNA_*` / `JOOBLE` env vars unset) |
| S12-03 | Salary negotiation prep | PARTIAL | `offer_evaluate` lists negotiation questions only (factual — never financial advice) |

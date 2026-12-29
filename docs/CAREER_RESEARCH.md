# Career Workspace — Company research + Offer evaluation

Two read-only, deterministic tools that close part of the "Career Intelligence"
gap. Both read the Master Career Profile only (plus the local job store, for
research), return text, and never write files, contact the network, or submit
anything.

Builders live in `agent/career_research.py` (pure, stdlib). Tools in
`tools/career_research_tools.py`. Both are registered and auto-approved
(read-only) in `plan_executor`.

## `company_research`

Compiles a brief for a company:

- **In your tracker** — roles already saved for that company (title, location,
  salary text, match score, status), and the observed salary range across them.
- **Your expectation** — from the profile, for context.
- **Research checklist** — what to verify (Glassdoor rating, recent news/funding,
  size, tech stack, interview process, comp bands, financial health).
- **Questions to ask them.**

It explicitly **does not fetch live web data** or invent ratings, revenue,
headcount or news — use web search for those and never treat the unverified items
as fact. When no roles are saved for the company it says so.

## `offer_evaluate`

Compares an offer against the user's **own** stated expectations:

- Accepts one offer (`base`, `currency`, `period`, `bonus`, `equity_value`,
  `benefits_value`, `location`, `company`, `role`) or an `offers` list to compare
  several side by side.
- **Region-aware**: if the offer location matches a `salary_expectations` region
  (e.g. an EUR Germany band), it compares against that, else the default
  `expected_salary`.
- Verdict: within / below / above expectation; `units_differ` when currency or
  period don't match (then it refuses to compare and says so); `no_expectation_set`
  when the profile has none.
- Flags missing parts (equity, bonus) instead of inventing them, and warns that
  total comp assumes every part shares the stated period.
- Lists clarifying / negotiation **questions**.

**Safety:** this is a factual comparison and a checklist only — **never personalized
financial or investment advice, and never an accept/reject recommendation**. The
decision is the user's; the disclaimer is printed every time.

## Routing (deterministic, no LLM — `outcome_compiler`)

- "company research …", "research … company/employer" → `company_research`
  (extracts the company name). Generic research ("research the latest AI trends")
  is **not** hijacked.
- "evaluate/assess/compare … offer", "negotiate offer" → `offer_evaluate`
  (best-effort extraction of base, currency and period from the phrase; the tool
  asks for a base salary if none is found).

## Tests — `tests/test_career_research.py`

Company brief with/without saved jobs and honest-scope note; the read-only tool and
its name requirement; offer verdicts (within/below/above), region-aware comparison,
units-differ flagging, missing-part flags without fabrication, location fit, the
not-financial-advice guarantee, multi-offer comparison ranking, the tool's
single/compare/missing-base paths, and deterministic routing.

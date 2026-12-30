# December 2026 Completion Plan

**Target:** 31 December 2026  
**Repository:** syedfahadiqbal7/VOICEASSISTANT  
**Implementation branch:** feature/short-lived-turn-credentials  
**Delivery target:** tested release candidate; production rollout remains gated by live infrastructure, provider credentials, and external acceptance evidence.

## Delivery rules

- Keep `IMPLEMENTATION_PROGRESS.md` as the implementation source of truth.
- Do not mark a release gate complete without code, automated tests, and validation evidence.
- Never enable remote commands without authenticated identity, workspace authorization, role checks, explicit approval, audit, and revocation enforcement.
- Never claim live TURN, Apollo, or HubSpot integration is operational until validated against real services.
- Use environment-backed secrets; never commit credentials, API tokens, signing keys, or customer data.
- Preserve tenant/workspace isolation across all Sales & Marketing records and background jobs.
- Keep provider integrations optional/configurable and fail closed when credentials or permissions are missing.

## Workstreams and acceptance gates

### A. Remote connectivity and secure command channel
1. Keep the latest green CI baseline and add mobile lifecycle/timeout regression coverage.
2. Implement authenticated ICE restart/reconnect and renegotiation with generation-bound offers/candidates, stale-message rejection, serialized state transitions, and authorization rechecks.
3. Implement session expiry/revocation propagation and TURN credential refresh.
4. Validate Coturn deployment configuration and document exact DNS, TLS, firewall, and secret requirements.
5. Run live mobile/desktop acceptance tests across separate NATs and forced TURN when infrastructure is available.

**Release gate:** No production claim until real relay and separate-network acceptance tests pass.

### B. Identity, authorization, and scanner admission
1. Inspect and complete self-hosted OIDC (Keycloak proposed), verified human identity, and security approval flows.
2. Enforce workspace ownership and RBAC on all protected operations.
3. Bind authorization and approval records to scanner-job admission.
4. Run scanner workers in isolated execution boundaries with resource/time limits.
5. Add real scanner integrations, bounded outputs, audit trails, and failure-safe job lifecycle.

**Release gate:** No scanner job or sensitive action may run without a verified actor, workspace permission, explicit required approval, and auditable authorization decision.

### C. Sales & Marketing Automation
1. Build tenant-isolated CRM foundation for companies, contacts, leads, activities, ownership, and source provenance.
2. Add Apollo authentication, lead discovery, company/contact enrichment, rate limits, pagination, and provider error handling.
3. Implement explainable lead scoring with persisted score factors and configurable criteria.
4. Add HubSpot OAuth/token lifecycle and bidirectional synchronization with idempotency, field mapping, conflict policy, retry/dead-letter handling, and duplicate prevention.
5. Build campaign drafting, review/approval, scheduling, execution ledger, follow-ups, suppression/unsubscribe enforcement, and audit history.
6. Add source-reconciled sales pipeline, revenue, campaign, and marketing analytics.
7. Add workspace isolation tests, provider contract tests, API tests, and end-to-end workflow tests.

**Release gate:** All ten Sales & Marketing acceptance criteria must be backed by automated tests and provider acceptance evidence. No campaign may send to suppressed/unsubscribed contacts.

## Time-boxed execution sequence

| Window | Primary focus | Exit evidence |
|---|---|---|
| 12–14 Dec | Remote mobile lifecycle tests, latest CI baseline, protocol design for ICE restart | Green CI and protocol/security tests |
| 15–18 Dec | ICE restart/reconnect, expiry/revocation, TURN refresh | Deterministic reconnect tests; deployment prerequisites documented |
| 19–21 Dec | OIDC, verified identity, approvals, workspace RBAC audit/fixes | Authorization matrix and negative tests |
| 22–23 Dec | Scanner admission and isolated worker/integration gaps | Deny-by-default admission and worker tests |
| 24–27 Dec | CRM foundation, Apollo, enrichment, explainable scoring | Provider contract tests and tenant isolation |
| 28–29 Dec | HubSpot sync, campaigns, follow-ups, suppression | Idempotent sync and campaign lifecycle tests |
| 30–31 Dec | Analytics reconciliation, full regression, security review, release notes | Release-candidate evidence and explicit unresolved-blocker list |

## External dependencies and release blockers

The following require owner-provided infrastructure or credentials and cannot be fabricated in code:
- Coturn public host/IP, DNS, TLS certificate, firewall/relay-port access, and protected shared secret.
- Apollo API credentials and permitted API plan/scopes.
- HubSpot developer app credentials, OAuth redirect configuration, and required CRM/marketing scopes.
- Keycloak deployment/issuer, client configuration, signing keys, and production identity policies.
- Real mobile devices and independent networks for NAT/TURN acceptance.

Where a dependency is unavailable, implement and test the secure integration boundary using deterministic fakes/contract tests, document the exact configuration, and keep the live release gate **blocked** rather than falsely marking it complete.

## Status at plan creation

- Remote DataChannel handshake/AEAD integration is present on the active branch; latest CI run #872 passed.
- Authenticated ICE restart/reconnect, live TURN acceptance, and real-network validation remain incomplete.
- The current implementation progress file does not evidence completed Keycloak/scanner work.
- The current branch tree contains generic sales/campaign skills but does not evidence a complete Apollo + HubSpot CRM and Marketing automation product. Treat the full Sales & Marketing gate as incomplete pending implementation and tests.

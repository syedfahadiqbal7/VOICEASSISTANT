# Voice Assistant — Master Implementation Plan

**Document role:** Master scope, architecture, implementation sequence and acceptance criteria  
**Last reviewed:** 2026-12-01  
**Repository:** [syedfahadiqbal7/VOICEASSISTANT](https://github.com/syedfahadiqbal7/VOICEASSISTANT)  
**Current implementation status:** See [IMPLEMENTATION_PROGRESS.md](IMPLEMENTATION_PROGRESS.md)

---

## 1. Product vision

Build a secure, local-first AI desktop assistant with a companion mobile application. The Windows desktop is the trusted authority for model interaction, policy decisions, approvals, tools, plugins, data and audit. The mobile application provides a secure remote interface; it must not become an independent authority for desktop execution.

The product should support three connectivity profiles:

1. **Local-only:** desktop UI and local agent; mobile API remains loopback-only.
2. **Trusted private network:** direct authenticated WebSocket over a trusted LAN or VPN, preferably WSS.
3. **Cross-network remote:** optional WebRTC DataChannel transport using authenticated signaling and TURN for NAT traversal. The relay is a transport service only; desktop authorization remains authoritative.

The product is intended to be self-hosted/local-first. A vendor-hosted relay or cloud execution model is not part of the current approved baseline.

## 2. Goals

- Provide useful local AI chat and voice interaction through Ollama-compatible models.
- Turn user requests into inspectable plans and controlled tool execution.
- Require policy checks and explicit approvals for sensitive operations.
- Verify outcomes, support cancellation and provide undo/recovery where possible.
- Support extensible plugins and skills with explicit permissions and safe failure behavior.
- Provide reliable scheduled jobs with transparent state, history and restart recovery.
- Protect local data with encryption, backup, recovery and operator-controlled retention.
- Provide a secure Flutter companion with device pairing, RBAC, approval and revocation.
- Enable optional cross-network mobile access without exposing a raw public desktop listener.
- Make development and release quality measurable through CI, physical acceptance, security review and operational runbooks.
- Add an on-premises Application Security & Compliance workspace for internal application security and PCI DSS evidence workflows.
- Add a Sales & Marketing Automation workspace for the user's own products/services and client organizations, with balanced operating cost.

## 3. Non-goals unless separately approved

- A cloud-hosted AI agent or cloud execution environment.
- Vendor-operated hosted relay or storage.
- Arbitrary remote shell/PowerShell or generic TCP tunneling.
- Remote desktop, screen capture/sharing, audio/video streaming through the WebRTC command bridge.
- Guaranteeing exactly-once delivery for arbitrary external side effects.
- Treating a plugin checksum or author field as cryptographic publisher authentication.
- Treating CI builds as proof of physical device, production network or security certification.
- Automatically enabling inactive integrations or personal automations without their prerequisites and explicit user configuration.
- Treating either approved new workstream as complete before its integrations, tests, approvals and operational acceptance gates pass.
- Unapproved active security scans against third-party/production assets or outbound marketing without consent, authorization and required approval.

## 4. Architecture and trust boundaries

### 4.1 Desktop application — trusted execution boundary

The Windows desktop owns:

- Conversation and session orchestration.
- LLM provider configuration and local Ollama interaction.
- Planner, tool registry, policy engine, approval gates and execution.
- Outcome verification, undo and audit.
- Plugin/skill loading and execution isolation.
- Scheduler and local automation.
- Encrypted persistence, backup, recovery and retention.
- Mobile API and authenticated remote-session authorization.
- WebRTC peer endpoint and loopback command adapter.

No mobile or relay claim may bypass desktop policy, RBAC, approval, rate limiting or audit.

### 4.2 Flutter mobile companion — untrusted client boundary

The mobile app may:

- Display transcript, assistant status, plans and schedule information.
- Submit user messages and supported speech input.
- Request supported schedule actions and undo.
- Receive and answer an approval challenge when its enrolled role permits it.
- Pair to a trusted desktop using short-lived QR challenges.
- Establish an optional remote WebRTC session after device authentication.

The mobile app must not receive desktop-only authorization tickets, private signing keys, TURN shared secrets or unrestricted execution capabilities.

### 4.3 API and direct transport

- FastAPI/WebSocket mobile API defaults to loopback.
- LAN mode is an explicit operator configuration.
- Devices are individually enrolled and assigned least-privilege roles.
- Server validates every message and rechecks role/revocation.
- Prefer WSS on untrusted networks.
- Raw desktop API must not be exposed directly to the public internet.

### 4.5 Isolated product workspaces

Voice Assistant remains the central assistant and workflow interface, but the new security and sales capabilities must be isolated workspaces with separate data boundaries:

- **Application Security & Compliance:** on-premises deployment for internal repositories, applications, test environments and compliance evidence. Scanner workers run with restricted permissions and network access; secrets and scan artifacts remain in the approved on-prem storage boundary.
- **Sales & Marketing Automation:** workspace separation for the user's own products/services and each client organization. CRM records, contacts, consent, provider credentials, campaigns and analytics must be tenant/workspace scoped.
- Both workspaces reuse platform identity, role checks, approval gates, audit, encryption, scheduling and rollback where appropriate; neither bypasses the central policy layer.
- Security scan results and sales contact data must not be mixed into general assistant memory by default.
- Outbound marketing actions and intrusive security tests require explicit authorization and auditable approvals.

### 4.4 WebRTC signaling and TURN

- Use maintained WebRTC implementations on desktop and Flutter.
- Signaling exchanges authenticated session metadata, SDP and ICE candidates only.
- TURN forwards encrypted WebRTC packets; it does not process application commands.
- Use short-lived, device-bound TURN credentials.
- WebRTC DataChannel is transport, not an authorization mechanism.
- Desktop verifies the enrolled device identity and issues its own short-lived command ticket.
- Desktop command traffic is adapted to the existing loopback `/ws` API so existing authorization, RBAC, approvals, rate limits and audit remain in force.
- Reconnect requires a fresh session and fresh authorization; do not replay queued commands.
- TURN must have no route to desktop LAN resources or local execution surfaces.

## 5. Functional scope and implementation requirements

### 5.1 Desktop AI assistant and conversation

**Requirements**
- Local Ollama-compatible chat and explicit model selection.
- Optional external model provider support only when explicitly configured.
- Text and voice interaction with graceful text-only fallback.
- Conversation history and local memory with data protection.
- Clear status/error reporting and cancellable operations.

**Acceptance criteria**
- App starts without requiring a cloud account.
- Missing audio/LLM dependencies fail gracefully without disabling unrelated features.
- Concurrent user turns do not corrupt shared state.
- History and audit survive normal restart and reject tampering/wrong encryption keys.

**Current state:** Implemented at source level; target Windows/Ollama/audio E2E validation remains.

### 5.2 Planning, policy and controlled execution

**Requirements**
- Convert user requests into structured, inspectable plans.
- Validate tool names, arguments, risk levels and success checks.
- Require approval for sensitive or multi-step actions according to policy.
- Enforce safe write roots and command/tool restrictions.
- Verify results after execution.
- Support cancellation and undo where a safe inverse or snapshot exists.
- Fail closed when policy evaluation or required verification fails.

**Acceptance criteria**
- Unknown tools and malformed arguments are rejected.
- Policy errors never permit execution.
- High-risk operations require the correct approval.
- A failed snapshot blocks a destructive write.
- A missing verification signal is not treated as success.
- Undo is only offered when a valid recovery record exists.

**Current state:** Implemented at source/regression-test level; full desktop E2E and target-machine validation remain.

### 5.3 Plugin and skill platform

**Requirements**
- Manifest-backed registration with exact declared exports.
- Integrity and archive validation.
- Explicit permission metadata and least-privilege defaults.
- Plugin crash containment and an OS-level sandbox for plugins that require stronger isolation.
- Clear distinction between verified integrity and publisher identity.
- Skill packs and custom skill authoring.

**Acceptance criteria**
- Invalid manifests, checksum mismatch, undeclared exports and archive traversal are rejected.
- Plugin registration is atomic.
- Privileged capability declarations cannot be silently downgraded.
- Sandbox failure never falls back to a less-safe execution path.
- Plugin logs and diagnostics do not expose secrets.

**Current state:** Core registry and a narrow Windows AppContainer pilot implemented. Remaining: broaden sandbox broker capabilities, migrate/validate more plugins, publisher signing/trust design, dependency policy and independent security review. Most current plugins remain same-user workers.

### 5.4 Scheduler and personal automation

**Requirements**
- One-time, interval and calendar recurrence.
- IANA timezone and daylight-saving behavior.
- Persisted job state and bounded retries.
- Cancellation and execution history.
- Stable execution identifiers and fail-closed recovery for ambiguous side effects.
- Personal automation catalogue whose entries remain disabled until handlers and integrations exist.

**Acceptance criteria**
- Restart does not blindly replay uncertain side effects.
- Retry and cancellation state is visible on desktop and mobile.
- Calendar jobs handle DST and invalid monthly dates deterministically.
- External integrations enforce execution IDs at their own side-effect boundary.
- A catalogue entry cannot run merely because it is listed.

**Current state:** Scheduler reliability and two local personal workflows implemented. Other 32 catalogue entries remain inactive pending real handlers, prerequisites and provider integrations. Exactly-once execution is not promised for arbitrary external side effects.

### 5.5 Data protection, backup and privacy

**Requirements**
- Authenticated encryption at rest for supported runtime stores.
- Protected key bootstrap, rotation and legacy migration.
- Portable encrypted backup/restore.
- Offline recovery kit and guarded key retirement.
- Explicit retention configuration and preview-before-purge.
- Redacted logs and diagnostics.

**Acceptance criteria**
- Wrong keys and tampered data fail closed.
- Restore validates archive integrity and path safety before writes.
- Key retirement requires all relevant stores/backups/recovery artifacts to be accounted for.
- Retention defaults off and purge requires explicit confirmation.
- Operational runbook explains shutdown/quiescence and recovery steps.

**Current state:** Core encryption, key management, backup/restore and retention controls implemented. Remaining: repeatable operator recovery drill, stronger all-writer quiescence enforcement and clarity about backup/snapshot erasure limits.

### 5.6 Mobile companion

**Requirements**
- Secure desktop connection settings and credentials.
- Chat/transcript/status and supported speech input.
- Schedule viewing and supported cancellation.
- Undo confirmation.
- Approval UX bound to the exact authenticated connection.
- Device enrollment, role assignment and revocation.
- Reconnect and error behavior that does not duplicate actions.
- Accessible, understandable connection and permission states.

**Acceptance criteria**
- No permanent credential appears in a QR code.
- Device role is resolved server-side.
- Viewer cannot submit commands; operator cannot approve; only admin/approver can approve.
- Revocation is enforced during active sessions.
- Credentials are stored using platform secure storage.
- Expired authentication does not reconnect indefinitely.
- Android/iOS permission denial and background/resume behavior are handled.

**Current state:** Main functionality and automated validation implemented. Remaining: physical Android/iOS test matrix, platform secure-storage verification, background/resume and production signing.

### 5.7 Remote QR session and WebRTC command transport

**Requirements**
- Remote QR is short-lived, versioned and bound to the selected enrolled device and desktop identity.
- Mobile proves possession of its enrolled Ed25519 identity.
- Signaling and SDP/ICE metadata are authenticated and replay-resistant.
- STUN/TURN supports real cross-network paths.
- DataChannel frames are bounded, allowlisted and rate-limited.
- Desktop authorization ticket is device-bound, short-lived and desktop-only.
- Commands pass through the existing loopback `/ws` authorization path.
- Device revocation, expiry, disconnect and shutdown revoke access.
- No automatic command replay on reconnect.
- Direct LAN/VPN WebSocket remains supported.

**Acceptance criteria**
- Invalid signature, wrong device, replay, expiry, revocation, malformed frame and oversized frame fail closed.
- Closing DataChannel/peer or desktop stops bridge tasks and revokes ticket.
- No command can bypass the existing server principal, RBAC, approval, policy, rate-limit or audit code.
- A remote session can be established from separate networks using TURN without inbound desktop port-forwarding.
- Cellular/CGNAT, double NAT, restrictive network and network-change tests pass on real devices.
- Expiry forces a new QR session; no stale authorization is reused.

**Current state:** WebRTC peer/signaling/ICE foundation and bounded command bridge are implemented in draft PR #85/#86. Latest CI on commit `2a94ff6` is pending. TURN production deployment and physical cellular/CGNAT acceptance are not complete. Four-hour default command ticket, eight-hour maximum and no automatic renewal are current documented policy.

### 5.8 Observability, QA and performance

**Requirements**
- Structured, redacted logs and useful operational status.
- Automated Python, Flutter, Android and unsigned iOS CI.
- Regression tests for security boundaries and lifecycle.
- Performance/load tests for desktop API, peer sessions, queues and TURN.
- Documented operational health, failure and recovery signals.

**Acceptance criteria**
- CI is green on the final commit for all required jobs.
- No secret, ticket, key or sensitive payload appears in logs.
- Resource limits and overload behavior are bounded and fail closed.
- Performance baselines and capacity assumptions are recorded.
- Physical acceptance is tracked separately from CI.

**Current state:** Structured diagnostics and multi-platform CI are present. Remaining: load/performance coverage, production monitoring/alerting, full E2E and security review.

### 5.10 Application Security & Compliance workspace — approved, not implemented

**Deployment constraint:** on-premises/internal. The workspace must support the user's own applications and authorized client environments only.

**Functional scope**
- Application/repository inventory, ownership, criticality, technology stack and scan authorization.
- SAST and code-quality/security analysis using selected Semgrep, CodeQL and/or SonarQube integrations.
- Software composition analysis, SBOM and vulnerability lifecycle using Dependency-Check, Trivy and Syft.
- Secret detection and prevention using Gitleaks.
- Authorized web/API dynamic testing using OWASP ZAP and, where licensed, Burp Suite.
- Windows desktop/static binary assessment using suitable tools such as BinSkim and Ghidra where applicable.
- PCI DSS v4.0.1 control/evidence register, owner, scope, status, due dates and traceable evidence.
- Normalize findings into one model with severity, confidence, asset, evidence pointer, remediation owner, due date, exception/acceptance, retest and closure state.
- AI-assisted explanation and remediation suggestions must cite the actual finding/evidence and remain human-reviewed.

**Architecture and safety**
- Central .NET 10 orchestration/API, PostgreSQL metadata, on-prem object/file storage (MinIO or controlled NAS), and a local AI provider where configured.
- Scanner workers are isolated, least-privilege and restricted to explicitly authorized targets. No automatic active scan against an unapproved host or production system.
- Store source code, scan artifacts and PCI evidence within the on-prem boundary. Redact secrets in logs and generated reports.
- Keep scan credentials and tokens in a protected secret store; never store them in prompts or ordinary logs.
- Existing Voice Assistant RBAC, approvals, audit, encryption and rollback apply to all privileged workflows.

**Acceptance criteria**
- A user cannot scan a repository, host or client environment without recorded authorization and scope.
- SAST/SCA/secret/web/API scan results are normalized and traceable to tool/version, scan time, target and evidence.
- False-positive suppression and risk acceptance are reasoned, owned, dated and auditable.
- Remediation and retest update the same finding lifecycle without deleting original evidence.
- PCI evidence has a named owner, control mapping, review status and history.
- Tests prove worker isolation, permission boundaries, secret redaction, tenant separation and safe failure behavior.
- No plugin or integration is marked complete while it is a placeholder or has untested side effects.

**Initial tool selection (subject to version/license validation):** Semgrep, CodeQL, SonarQube, Gitleaks, OWASP Dependency-Check, Trivy, Syft, OWASP ZAP, Burp Suite (licensed use), DefectDojo, BinSkim and Ghidra.

**Current state:** Initial authorization-scope and encrypted engagement-persistence foundation implemented in draft PR #87 at commit `21eae95864b533442210898a48171413f42ee029` and validated by successful CI run [#46654252222](https://github.com/syedfahadiqbal7/VOICEASSISTANT/actions/runs/46654252222). This is not yet a usable end-to-end scanning workspace: authenticated authorizer verification, workspace RBAC, scanner admission integration, worker isolation, DNS/egress controls, scanner adapters, normalized findings and PCI evidence lifecycle remain outstanding.

### 5.11 Sales & Marketing Automation workspace — approved, not implemented

**Target users:** the user's own products/services and separate client organizations.

**Functional scope**
- Prospect discovery and company/contact research through connected, approved providers.
- Explainable lead scoring based on configured fit, intent and engagement criteria.
- CRM pipeline, account/contact history, tasks, notes and opportunity stages.
- Campaign planning and segmentation for email/content/social workflows supported by connected providers.
- Follow-up scheduling, task queues and response tracking.
- Performance dashboards for lead sources, funnel conversion, campaign engagement and ROI where provider data supports it.
- Separate workspaces for own business and every client; support role-based access and client-specific reporting.

**Architecture and safety**
- Use HubSpot as the proposed CRM system of record and Apollo as the proposed prospecting source, subject to account/plan and API validation.
- Provider integrations are connector-based and must be replaceable; do not hard-code one vendor into core orchestration.
- Keep provider credentials, contacts, consent records, campaigns and analytics scoped to the correct workspace.
- Require human approval before sending outbound messages, bulk outreach, publishing content or changing live campaign settings.
- Enforce consent, unsubscribe/opt-out, suppression lists, provider terms, rate limits and audit.
- AI may draft and prioritize; it must not autonomously send bulk campaigns or invent prospect facts.

**Acceptance criteria**
- Own-business and client workspaces cannot read or mutate one another's records.
- Every lead score exposes its factors and source evidence.
- Outbound messages and campaign changes require the configured approval gate.
- Opt-outs and suppression lists are enforced before any send.
- CRM synchronization is idempotent, auditable and handles provider rate limits/retries.
- Dashboards clearly distinguish measured provider metrics from estimates.
- Tests cover permissions, consent, tenant isolation, connector failures and duplicate event delivery.

**Initial tool selection (balanced budget):** HubSpot CRM (Free tier where sufficient) as proposed CRM source of truth; Apollo as proposed prospecting provider; defer higher-cost analytics/SEO services such as Supermetrics and Ahrefs until validated demand justifies them. Provider plans, API permissions and terms must be checked before implementation.

**Current state:** Approved roadmap scope only. No claim is made that the integrated sales/marketing workspace is implemented.

### 5.9 Deployment, packaging and release

**Requirements**
- Reproducible Windows setup and dependency installation.
- Clear local-only, LAN/VPN and self-hosted WebRTC/TURN deployment profiles.
- Protected signing keys and release pipeline.
- Versioning, rollback, upgrade and configuration migration.
- Backup, support, incident-response and operational runbooks.

**Acceptance criteria**
- Clean Windows machine install/uninstall/upgrade is repeatable.
- Android package is signed with a protected production keystore.
- iOS archive/IPA is signed with valid identity and provisioning.
- Secrets are supplied through secure deployment configuration and never committed.
- Rollback and recovery procedures are rehearsed.

**Current state:** Developer setup and CI artifacts exist. Production Windows installer and production Android/iOS signing are outstanding.

## 6. Implementation roadmap and phase gates

| Phase | Work package | Status | Exit gate |
|---|---|---|---|
| 0 | Security baseline and project foundation | Completed for scoped controls | Regression baseline and documented threat boundaries |
| 1 | Desktop reliability, planner/executor and recovery | Implemented | Target Windows E2E validation |
| 2 | Plugin registry, permissions and isolation | Partial / pilot complete | Broader sandbox and independent security review |
| 3 | Encrypted persistence, backup and privacy | Implemented | Operator recovery drill |
| 4 | Flutter companion, API, pairing and RBAC | Implemented | Physical Android/iOS acceptance |
| 5 | Desktop UX and lifecycle | Source implementation complete | Interactive Windows GUI/audio/Ollama validation |
| 6 | QA, observability and performance | Partial | E2E, load tests and monitoring |
| 7 | Deployment and release | Partial | Installer, signing, upgrade/rollback and runbooks |
| 8A | Signed remote QR and WebRTC peer transport | Implemented in draft PR #85 | CI + protocol/security review + TURN/network acceptance |
| 8B | WebRTC command bridge | Implemented in draft PR #86 | CI + authorization/lifecycle tests + physical acceptance |
| 9A | Application Security & Compliance workspace | Authorization scope + encrypted engagement persistence implemented; integration incomplete | Authenticated approval/RBAC, scanner admission, worker isolation/egress controls, on-prem scanner integrations, evidence lifecycle and authorized target acceptance |
| 9B | Sales & Marketing Automation workspace | Approved; not implemented | CRM/prospecting/campaign connectors, consent, tenant isolation and end-to-end acceptance |
| 10 | Production readiness | Not complete | Independent security review, real-world acceptance and release gates |

Phases can be worked in parallel only where dependencies allow. Phase 8B depends on 8A. Production release must not bypass the physical-device and security gates.

## 7. Immediate execution order

1. Keep PR #85–#87 draft and unmerged; complete code review of WebRTC lifecycle, ticket expiry, device revocation, malformed frames and queue limits.
2. Confirm PR #85 base CI and ensure stacked PR diffs are clean.
3. Deploy a controlled TURN test environment with short-lived credentials and TLS.
4. Run separate-network acceptance on real Windows + Android/iOS devices, including cellular/CGNAT.
5. Complete desktop Windows/Ollama/audio and mobile physical-device validation.
6. Run backup/recovery drill, scheduler restart/uncertain-outcome drill and plugin isolation review.
7. Complete performance/load and independent security review.
8. Complete installer, signing, deployment documentation, rollback and support runbooks.
9. Continue Security workspace in dependency order: verified human authorizer identity and approval evidence; workspace ownership/RBAC; scanner-job admission gate; worker isolation/DNS/egress/resource controls; real on-prem SAST/SCA/secret scanner adapters; normalized findings and PCI evidence lifecycle.
10. Implement Sales & Marketing Automation for own-business and client workspaces with CRM/prospecting/campaign integrations, consent enforcement and human approvals.
11. Prepare release candidate only after all exit gates pass.

## 8. Release acceptance checklist

A production release candidate is acceptable only when all of the following are evidenced:

- [ ] All required CI jobs pass on the exact release commit.
- [ ] No unresolved critical/high security finding remains.
- [ ] Desktop chat/planning/approval/tool execution/verification/undo passes on supported Windows.
- [ ] Ollama and audio behavior is verified, including graceful failure modes.
- [ ] Plugin permission and sandbox behavior is documented and tested.
- [ ] Scheduler restart, retry, cancellation and uncertain outcome behavior is tested.
- [ ] Backup restore and key recovery drill succeeds.
- [ ] Android and iOS physical-device tests pass.
- [ ] Direct LAN/VPN and remote WebRTC/TURN paths pass the acceptance matrix.
- [ ] Cellular/CGNAT and restrictive-network behavior is proven, or explicitly excluded from supported deployment.
- [ ] Device revocation, expiry, replay, malformed-frame and overload cases fail closed.
- [ ] Logs and diagnostics are checked for secrets and sensitive payload leakage.
- [ ] Windows installer and signed mobile release packages are reproducible.
- [ ] Upgrade, rollback, incident response and support runbooks are reviewed.
- [ ] Owner approves release.

## 9. Scope change control

Any new product capability not described in this plan must have a short scope decision before implementation:

1. User problem and expected outcome.
2. User roles and workflows.
3. Data handled and privacy/security impact.
4. Architecture and dependencies.
5. Acceptance criteria and test strategy.
6. Delivery phase, operational cost and support impact.

The Application Security & Compliance and Sales & Marketing Automation workstreams above are already approved scope. Any additional capability outside this plan still requires an explicit scope decision and must be reflected in the progress document.

## 10. Document maintenance

- `MASTER_IMPLEMENTATION_PLAN.md` is the source of truth for approved scope, architecture, requirements, phase sequence and release gates.
- `IMPLEMENTATION_PROGRESS.md` is the source of truth for current completion, commits, CI outcomes, physical acceptance and open blockers.
- Update both when scope or architecture changes.
- Update the progress document after each meaningful code milestone and CI result.
- Keep planned, implemented, CI-validated, physically accepted and production-released as separate statuses.

# VoiceAssistant implementation progress

## Baseline and source of truth

- Canonical source: syedfahadiqbal7/VOICEASSISTANT.
- Active implementation branch: feature/short-lived-turn-credentials.
- Work is based on the official GitHub repository, not the older uploaded ZIP snapshot.

## Completed in this workstream

### Authenticated ICE configuration endpoint

- Added strict STUN/TURN URL validation and Coturn REST short-lived credentials bound to expiry and device ID.
- Added HTTPS-only GET /remote/ice-servers, protected by active device-bound remote-session tickets and per-device rate limiting.
- Shared TURN secret is never returned to clients.
- Responses use Cache-Control: no-store, private and Pragma: no-cache.
- Added Python unit/API regression tests and included them in Windows CI.

### Self-hosted Coturn deployment foundation

- Added docker-compose.turn.yml with a pinned Coturn image, required-secret/public-IP interpolation, TLS certificate mounts, bounded relay ports, disabled CLI, peer restrictions, read-only root filesystem, dropped Linux capabilities, and no-new-privileges.
- Added .env.turn.example with placeholder-only values.
- Added docs/COTURN_DEPLOYMENT.md covering setup, DNS/TLS, firewall ports, secret handling/rotation, and validation limits.
- Added tests/test_turn_deployment.py to validate Compose YAML and security-sensitive deployment invariants.
- Added the deployment test to the Windows CI regression command.

### Mobile ICE configuration client foundation

- Added IceServerConfiguration with strict response shape, URL scheme/authority/query, expiry, TURN credential format, device binding, and cache-policy validation.
- Added authenticated HTTPS fetch support using the active session ID, ticket, and paired device ID; redirects are rejected and response size/time are bounded.
- Added Flutter unit tests for valid STUN/TURN parsing, expired/overlong credentials, malformed URLs, embedded credentials, mismatched device binding, and HTTPS-only endpoint enforcement.
- The validated ICE configuration is now consumed by the mobile RTCPeerConnection offerer and the desktop WebRTC peer.

### Mobile WebRTC peer and DataChannel transport

- Added the `flutter_webrtc` dependency and a mobile RTCPeerConnection implementation using the authenticated ICE configuration and existing signed signaling client.
- Added an on-demand mobile offerer lifecycle: creates an ordered SCTP DataChannel, creates/sets a local SDP offer, sends the signed offer, applies a verified SDP answer, and exchanges bounded ICE candidates.
- Buffers local ICE candidates until the signed SDP offer is sent, and queues bounded remote candidates received before the answer is applied.
- Integrated the peer lifecycle with `WebSocketService`; after the owner-approved signed remote QR session establishes authenticated signaling, mobile automatically creates the SDP offer and ordered DataChannel. Peer state is exposed and peer resources are closed with remote-session cleanup.
- The DataChannel is transport-only at this stage. Incoming application frames are deliberately drained and discarded; no commands are sent or accepted until the authenticated ephemeral-key handshake, AEAD framing, and command authorization protocol are implemented.
- Added unit tests for ICE candidate shape, type, size, and media-index validation.
- The desktop aiortc peer and in-process relay attachment are now implemented; end-to-end negotiation still awaits CI and real device/network validation.

### Desktop WebRTC peer and local signaling attachment

- Added an in-process desktop signaling adapter that attaches the local WebRTC worker to the existing relay without opening another localhost port or weakening the loopback-only desktop signaling boundary.
- The adapter reuses the same relay verification path for mobile signatures, session/device binding, sequence/replay checks, rate limits, and periodic active-session revalidation.
- Added a desktop aiortc RTCPeerConnection worker. It receives the mobile signed SDP offer, validates it, creates and sends a signed SDP answer, and accepts bounded trickled ICE candidates.
- Desktop ICE servers are built from the same server-side STUN/TURN environment policy and use device-bound, short-lived Coturn REST credentials. TURN shared secret remains local to the desktop/server and is not sent to the mobile peer.
- The desktop QR session UI starts the local peer only after the device-bound session becomes active, and revocation/expiry stops the peer. The mobile app automatically starts its offerer after the authenticated signaling channel is established.
- Added pinned aiortc 1.17.2 and PyAV 18.1.1 dependencies; PyAV is pinned to a release with CPython 3.11 Windows ABI3 wheels. Added Windows CI tests for desktop ICE config, candidate validation, signed answer generation, and local signaling queue behavior.
- The DataChannel is accepted only when its label and ordered mode match the protocol, but application frames are intentionally discarded. No remote commands are dispatched until the authenticated ephemeral-key handshake, AEAD framing, and command authorization protocol are implemented.
- This is a desktop negotiation foundation, not a verified end-to-end mobile/desktop connection. No live TURN allocation or separate-NAT test has been performed.

### Mobile signed signaling client foundation

- Added `RemoteSignalingService` for the authenticated mobile signaling WebSocket at `/remote/signaling/mobile/{session_id}`.
- Connects only through the trusted HTTPS desktop endpoint upgraded to WSS and sends the device ID, session ID, and short-lived session ticket in authentication headers.
- Signs outbound SDP/ICE signaling envelopes with the paired mobile Ed25519 identity and verifies inbound desktop signatures against the pinned desktop public key.
- Enforces session/sender/recipient binding, bounded message lifetime, supported signaling message types, canonical signatures, and monotonically increasing sequence numbers.
- Serializes both inbound verification and outbound signing/sends so asynchronous crypto cannot reorder protocol sequence numbers.
- Added unit tests for valid signatures, identity/session mismatch, expiry, replay/out-of-order sequence, unsupported message types, tampering, and malformed signatures.
- Integrated the ICE configuration and signed signaling client into `WebSocketService` for signed remote-session QR connections: after the authenticated desktop WebSocket connects, the mobile app fetches fresh device-bound ICE configuration and opens the authenticated WSS signaling channel.
- Exposes the validated ICE server list, signaling connection state, a verified-envelope callback for the future WebRTC peer, and a typed signaling send method.
- Closes the signaling channel and clears transient ICE state on reconnect, manual disconnect, forgotten connection, remote-session revocation/expiry, `session.end`, and service disposal.
- The signaling WebSocket handshake is awaited with a bounded timeout before the client reports it connected.
- The mobile signaling client is connected to the mobile RTCPeerConnection lifecycle; the desktop peer is now attached through the same authenticated relay path.


### Ephemeral remote-channel key schedule foundation

- Added a shared X25519 + HKDF-SHA256 key schedule in Python and Dart using the same protocol domain separator, canonical context JSON, salt derivation, HKDF info string, and directional 32-byte key split.
- Context binds the derived key material to protocol version, session ID, mobile device ID, and desktop identity ID. Mobile-to-desktop and desktop-to-mobile keys are distinct.
- Added deterministic cross-language interoperability vectors and negative tests for malformed public-key lengths and invalid context identifiers.
- This commit adds primitives only. It does not yet exchange handshake messages, authenticate ephemeral public keys, instantiate AES-GCM/AEAD frames, or enable DataChannel application messages. Both peers must authenticate the complete handshake transcript with their already-pinned Ed25519 identities before any derived key can be used.

## Verification

- CI run #778 (run ID 48036604927) succeeded:
  - Windows Python regression suite: 542 passed.
  - Phase 0 smoke tests: 16 passed.
  - Flutter analyzer and 38 tests passed.
  - Android release APK build passed.
  - Unsigned iOS Simulator build passed.
- CI run #782 (run ID 48040030668) succeeded after the Coturn deployment additions:
  - Windows Python regression test step passed.
  - Phase 0 smoke test step passed.
  - Flutter analyzer and test step passed.
  - Android APK build passed.
  - Unsigned iOS Simulator validation passed.
  - GitHub Release was skipped as expected for a non-tag workflow event.
- CI run #796 (run ID 48044398057, head a2d8e312c919f2ce3e48179387bfb51913c0fc36) succeeded after the mobile ICE configuration client and tests were added:
  - Windows Python regression suite: 546 passed.
  - Phase 0 smoke tests: 16 passed, 0 failed.
  - Flutter analyzer passed and all 44 Flutter tests passed.
  - Android APK build passed.
  - Unsigned iOS Simulator build passed.
  - GitHub Release was skipped as expected for a non-tag workflow event.
- CI emitted forward-compatibility warnings that the current Android Gradle, Kotlin and Gradle versions will need upgrades before future Flutter releases; these are warnings, not failures.
- CI run #650 (run ID 48065058443, head 6b2ed863525688b909641864ff4d9ccdd46e58df) succeeded after the signed mobile signaling client and tests were added:
  - Windows Python regression suite: 546 passed.
  - Phase 0 smoke tests: 16 passed, 0 failed.
  - Flutter Analyze passed and all 50 Flutter tests passed.
  - Android release APK build passed.
  - Unsigned iOS Simulator build passed.
  - GitHub Release was skipped as expected for a non-tag workflow event.
- CI run #400 (run ID 48240005049, head 8039e436e1962aac5c938edd448b6420108ecd17) succeeded after mobile session-lifecycle integration:
  - Windows Python regression suite: 546 passed in 333.48 seconds.
  - Phase 0 smoke tests: 16 passed, 0 failed.
  - Flutter Analyze passed and all 50 Flutter tests passed.
  - Android release APK build passed (67.1 MB).
  - Unsigned iOS Simulator build passed.
  - GitHub Release was skipped as expected for a non-tag workflow event.
- No Coturn server has been provisioned or started. No live TLS, public firewall, relay allocation, or separate-NAT acceptance test has been performed.

## Remaining cross-network implementation

1. Validate the desktop aiortc peer, failure cleanup, and strict ICE candidate parsing in the latest Windows CI; then add a real in-process aiortc DataChannel negotiation test.
2. Implement and verify the cross-platform ephemeral-key handshake and AEAD-protected DataChannel framing, binding keys to desktop/mobile identities, session ID, and device ID.
3. Define a strict command allowlist and route only AEAD-authenticated, role-authorized, explicitly approved actions to the existing desktop bridge. Keep all other DataChannel messages rejected.
4. Add reconnect, ICE restart, revocation propagation, session timeout, and TURN credential refresh.
5. Provision a public/self-hosted Coturn host, DNS, certificate, firewall and protected shared secret; verify real relay allocations.
6. Run Windows desktop runtime tests and real mobile/desktop acceptance tests across separate NATs, including forced TURN relay.

Current capability includes authenticated remote-session QR redemption, short-lived ICE configuration retrieval, Coturn deployment scaffolding, mobile WebRTC offerer transport, and a desktop aiortc peer attached to the authenticated signaling relay. Cross-network connectivity has not been proven in a real deployment, and remote command/control is NOT operational because the DataChannel application protocol remains disabled.

- CI run #811 (run ID 48242329566, head 953d4ebfa1aee1d17f24f5b1ebc24c94abb2b084) succeeded after the mobile WebRTC peer/DataChannel transport: Windows regression tests and Phase 0 smoke tests passed, Flutter Analyze and all Flutter tests passed, Android APK build passed, and unsigned iOS Simulator build passed.
- CI run #821 (run ID 48246963342, head 8632c5605519c3072540963dfb4247861892ca4f) completed successfully after desktop WebRTC peer integration: Windows dependency installation, Python security/reliability regression suite, Phase 0 smoke tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator build all passed. Release publishing was skipped as expected for a non-tag event.
- Follow-up hardening now guarantees the desktop peer closes its local signaling attachment even when session authorization or peer-connection creation fails. ICE candidate parsing now requires a media-section reference and rejects unsupported component/protocol/port/type attributes. Added regression tests for both cleanup failure paths and candidate validation.
- CI run #823 (run ID 48257125470) was queued for the cleanup and candidate-parser changes; additional cleanup tests were committed immediately afterward, so verify the newest branch-head CI before treating these follow-up changes as validated.

- CI run #826 (run ID 48266367559, head ecfc970514a3c4bd455e914e3b5d2ed910ffc337) succeeded: Windows Python regression suite, Phase 0 smoke tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator build all passed. The real in-process aiortc DataChannel negotiation regression test is included in that run.

- Follow-up key-schedule implementation is committed on the active branch: Python and Dart X25519/HKDF-SHA256 primitives plus cross-language fixed-vector tests. CI for these additions is pending; application DataChannel traffic remains disabled.

## Latest remote-channel security hardening (2026-12-10)

- Added the cross-platform AES-256-GCM frame codec in Python and Dart. Frames authenticate a version/direction/sequence header, enforce a 64 KiB plaintext ceiling, reject tampering and out-of-order/replayed frames, and use independent directional keys. Cross-language fixed-vector and negative tests are included.
- Added signed X25519 handshake primitives in Python and Dart. The mobile hello is signed by the paired Ed25519 identity; the desktop response binds the full context and both ephemeral keys and is signed by the desktop identity pinned from the QR. Both sides derive the same two directional keys only after signature verification.
- Desktop handshake replay protection now defaults to one bounded, thread-safe process-wide replay cache shared across peer instances. Callers may inject a dedicated cache for isolated tests.
- Added a regression test proving that a signed client hello cannot be replayed through a second desktop handshake instance when the default cache is used.
- CI run #842 passed on the previous branch head before this latest replay-cache hardening. The commits for the shared replay cache and its regression test have triggered a new CI run; their validation is pending.
- Important limitation: the signed handshake and AEAD codecs are still primitives, not yet wired into the live mobile/desktop DataChannel. No encrypted finish confirmation has been exchanged. The DataChannel remains transport-only and all application command frames remain discarded. Do not describe the remote-control channel as secure or operational yet.

## Next implementation task

Integrate the signed handshake and AEAD finish exchange into the actual DataChannel lifecycle on both peers. The channel must remain unusable until client_finish and server_finish authenticate successfully. Re-check active session authorization/revocation before each handshake transition and each frame. After secure establishment, continue rejecting application commands until the separate command allowlist, role authorization, and explicit human-approval gate are implemented. Add in-process end-to-end tests for the complete encrypted handshake/finish exchange before enabling any application payload handling.

## Live DataChannel handshake integration (2026-12-10)

- Wired the desktop aiortc DataChannel to accept only a bounded signed `client_hello`, validate it against the paired mobile identity and active session context, and return the signed `server_hello`.
- The desktop creates separate directional AES-GCM codecs only after the signed handshake verifies. It requires encrypted `client_finish`, sends encrypted `server_finish`, and waits for an encrypted `client_ack` before marking its side established. This final acknowledgement prevents the desktop from treating a merely transmitted server finish as proof that the mobile peer authenticated it.
- Wired the mobile Flutter DataChannel to create/sign `client_hello` using its paired mobile identity, verify the pinned desktop `server_hello`, derive directional keys, and exchange encrypted `client_finish` / `server_finish` / `client_ack` confirmations. Mobile marks its side established only after validating `server_finish` and sending the encrypted acknowledgement.
- Both peers re-check active session authorization around handshake transitions and authenticated frame processing. Unexpected/malformed protocol input fails closed and closes the DataChannel.
- After finish succeeds, authenticated application frames are still discarded. No remote command, desktop bridge action, or other application payload is dispatched; command allowlist, role/RBAC checks, and explicit human approval remain separate prerequisites.
- Added a real in-process aiortc regression intended to exercise signed hello verification, server signature verification, all three encrypted finish messages, and revocation re-check over SCTP. Latest CI must validate this integration before it is treated as complete.
- Remaining validation: confirm Windows Python tests, Flutter analyzer/tests, Android build, and iOS simulator validation on the new branch head; then add Flutter-side lifecycle tests, handshake timeout/reconnect handling, and real device/TURN acceptance.

- CI run #858 (run ID 48512759858, head 0a91c93fabbc1dd44136d50eeec7c710a52266e3) completed: Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation passed. Windows Python regression suite had 567 passed and one failure in the new live DataChannel handshake test.
- Root cause from the Windows job log: the DataChannel handler read `handshake_id` from the `DesktopRemoteChannelHandshake` object, but the accepted identifier is returned by `accept_client_hello` as `DesktopHandshakeResult.handshake_id`. This caused the desktop handler to fail before sending encrypted `server_finish`; the test then timed out waiting for that frame.
- Fixed by storing the verified result's handshake ID on the desktop peer and using that value for both encrypted finish and acknowledgement validation. Commit: `158cf939a768a4f345bb6069252b8caf5373c31f`. CI for this fix is pending; do not mark the handshake integration validated until the new Windows run passes.

- CI run #860 (run ID 48549870480, head `b26f1ad25ca1fc8ffc5b53badc984cc5ad807d00`) confirmed the previous handshake-ID fix was incomplete: the desktop still referenced `self._channel_handshake.handshake_id` when constructing `server_finish` and validating `client_ack`. Windows Python tests: 567 passed, 1 failed; Flutter validation/Android build and unsigned iOS Simulator validation passed.
- Corrected both remaining accesses to use the accepted result's stored `self._channel_handshake_id`. Commit: `3b73eadc2a1fae2289d5e8aa523857963cbcadc9`. New branch-head CI is required before marking the handshake test green.


## DataChannel ordering and handshake timeout hardening (2026-12-11)

- CI run #862 (run ID 48566599742, head `b1465b5c114c045e2085a41a92fa31dae5c9d12c`) completed successfully: Windows Python regression suite, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation all passed. GitHub Release was skipped as expected for a non-tag event.
- Serialized desktop DataChannel message processing through a fair `asyncio.Lock`; concurrent callbacks can no longer overlap protocol state transitions or AEAD receive-sequence updates. Added an arrival-order/non-overlap regression test.
- Added a bounded 15-second desktop handshake deadline. If the client does not complete the signed/encrypted finish and acknowledgement exchange, the DataChannel and signaling session fail closed. Added a timeout regression test.
- Added the matching 15-second mobile handshake deadline. It is cancelled after successful server-finish verification/acknowledgement and during peer cleanup.
- Commits: desktop serialization `10e4dff428238e3f67a54b75a0f59b7c4e0022fd`; serialization regression `2f77c82caacd2370e7b5c006a72cb7bf20d7cbca`; desktop timeout `6da2fd5073207b63ef3141c61e0d4a6baecaf419`; timeout regression `dc8c91ac88858633fa76a9a3922c9c566add99d6`; mobile timeout `42edb8955f2ff88bb8477ba204ff55752c07cba0`.
- Validation for these new commits is pending the latest branch-head CI. Mobile message processing already uses a serialized Future queue; no duplicate queue implementation was added.
- Remaining: add focused Flutter lifecycle/timeout regression coverage, verify the new desktop tests and mobile timeout in CI, then proceed to reconnect/ICE restart and real-device/TURN acceptance. Do not enable application commands; RBAC, explicit human approval, and command authorization remain prerequisites.


## CI #868 and bounded disconnect recovery (2026-12-12)

- CI run #868 (run ID 48734065998, head `f320a76d86a2fd4579d8c3f00194491dd93efbc5`) completed successfully. Windows Python security/reliability regression tests, Phase 0 smoke tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation passed. Release publishing was skipped as expected for a non-tag event.
- Added bounded disconnect recovery cleanup on both peers. Mobile cancels the grace timer if the peer returns to Connected; if it remains Disconnected for 8 seconds, or enters Failed/Closed, it closes the peer and clears transport resources. Desktop uses the same 8-second grace period, cancels it on recovery, and closes the signaling attachment if the connection remains disconnected or becomes failed/closed.
- Added desktop regression tests for timeout cleanup and successful recovery cancellation. A test-stub correction was committed after review.
- Commits after the green CI: mobile recovery `08214d67207d86c8bc1a591090f12b1ca8c4e58c`; desktop recovery `7cde149cd42a19e0c637e0b9891647420be80d77`; desktop recovery tests `b7fbff55404ec5060dd0fb78726f37e0a84e5429`; test stub correction `f46f1a08741f52d08fbef4400ca79eb351a2ff2d`.
- These changes provide bounded failure cleanup, not ICE restart or automatic reconnection. The signaling protocol currently accepts only the initial SDP offer; renegotiation/ICE restart needs a separately specified authenticated flow and replay-safe offer generation. Do not imply that reconnection is implemented.
- Validation for the new disconnect-recovery commits is pending the latest branch-head CI. Remaining: add mobile lifecycle regression coverage, validate current Windows/Flutter/iOS/Android jobs, then design authenticated ICE restart/reconnect and proceed to real device/TURN acceptance.
- Application commands remain disabled pending the separate command allowlist, workspace RBAC, verified human identity, and explicit human approval gates.


## December 2026 completion execution (2026-12-12)

- Added `DECEMBER_2026_COMPLETION_PLAN.md` with the 31 December release-candidate target, remote transport/security, identity/RBAC/scanner, and Sales & Marketing workstreams, acceptance gates, sequencing, and external dependencies.
- CI run #872 (run ID 48961430754, head `72c3155edf7b410c6dc232eec9f47f269ac8b340`) completed successfully across Windows Python tests, Flutter validation, Android build, and unsigned iOS simulator validation.
- Began the next mobile lifecycle testability task by extracting the transient-disconnect grace timer into a pure Dart `RemoteDisconnectRecovery` component. It is integrated into `MobileWebRtcPeer` and has focused tests for recovery cancellation, timeout, disposal, and invalid duration.
- This lifecycle extraction and its tests are not yet CI-validated. The December plan is a target, not a claim that all milestones can be guaranteed; live provider credentials, Coturn infrastructure, Keycloak configuration, and real-device/network acceptance remain external dependencies.


## Sales & Marketing CRM foundation (2026-12-14)

- Added a provider-neutral CRM persistence foundation in agent/sales_crm.py: companies, contacts, leads, workspace-scoped listing, and lead qualification updates.
- CRM records are stored with the existing authenticated encryption and atomic-write mechanism; a cross-process OS file lock serializes reads/writes.
- Every operation requires a workspace authorization callback and verified actor ID. Missing/failed authorization denies access. This is an enforcement seam, not a claim that the wider application already has a complete identity/RBAC service.
- Duplicate company domains, contact email addresses, and Apollo/HubSpot external IDs are rejected within the workspace; the same identities may exist in separate workspaces.
- Lead scores are deterministic and explainable: persisted factors carry their individual point contributions. No provider OAuth, Apollo discovery/enrichment, HubSpot sync, campaign execution, or user-facing CRM UI is included in this foundation.
- Added focused tests for encryption, tenant isolation, cross-workspace relationship rejection, authorization fail-closed behavior, duplicate prevention, explainable scoring, validation, and corrupt-store handling. CI validation is pending.


## Apollo lead-discovery and enrichment adapter (2026-12-14)

- Added `agent/apollo_client.py` with fixed-host Apollo API-key authentication, bounded connect/read timeouts, redirects rejected, TLS verification enabled, streaming response-size limits, sanitized failures, and strict search filters/pagination.
- Added explicit opt-in confirmation for credit-consuming person/company enrichment. Personal-email and phone reveal flags remain false; the adapter does not persist provider payloads or log credentials.
- Added mocked contract/security tests for endpoint/header shape, pagination limits, redirect rejection, response bounds, HTTP/network errors, input validation, enrichment credit confirmation, and environment configuration.
- This is a provider adapter boundary only. No Apollo credentials or live provider acceptance test were available; no CRM import job, background sync, or user-facing lead-discovery UI is claimed complete.
- CI run #877 passed for the CRM foundation. Apollo adapter validation is pending the next branch-head CI.


## Apollo API contract correction (2026-12-14)

- CI run #878 (run ID 49220551782, head `d1aa2d51c015e56c09401e08ddc628f0d40a9da5`) passed: Windows Python regression tests, Flutter Analyze/tests, Android APK, and unsigned iOS Simulator build. Release publishing was skipped as expected for a non-tag run.
- Official Apollo API documentation review found that People Search returns Apollo person IDs but not email/phone, and People Match accepts a search result's person ID. The previous adapter did not accept that ID and sent People Match identifying fields in the JSON body rather than query parameters.
- Corrected People Match to accept `person_id` (mapped to Apollo's `id` query parameter), send identifying fields as query parameters, send `Cache-Control: no-cache`, and retain disabled personal-email/phone reveal defaults. Added focused regression tests.
- This correction is committed separately and requires a new branch-head CI run. Live Apollo credentials and real provider acceptance remain unavailable; do not mark the live integration gate complete.

## Bounded Apollo-to-CRM import workflow (2026-12-15)

- Added a public fail-closed CRM authorization check so integrations can verify workspace permission before making provider calls.
- Added `agent/apollo_crm_import.py`: discovery preview returns only a small sanitized set of fields and does not persist raw Apollo search payloads; preview authorization is checked before Apollo is contacted.
- Import requires explicit credit-spend confirmation, accepts at most 10 unique person IDs, performs a fresh authorized search and verifies every selected ID is still present before any enrichment call.
- Enrichment is performed only for selected IDs. Contacts are created only when Apollo returns a syntactically valid email; organization/company association is made only when a new company record is safely created. Duplicate CRM records are counted and skipped.
- Added focused tests for sanitized preview, no enrichment without approval, bounded/validated selections, fresh-search ID validation, successful company/contact/lead creation, missing-email skips, and authorization before provider calls.
- Added the new tests to Windows CI. Validation is pending on the branch-head run.
- Current limitations: no UI, OAuth, background queue, automatic retry, HubSpot sync, or live Apollo provider acceptance. The importer is an application service foundation; callers must supply the existing trusted workspace actor and authorization-backed CRM store.

## HubSpot CRM API adapter foundation (2026-12-15)

- Added `agent/hubspot_client.py` using the fixed `https://api.hubapi.com` origin and bearer-token authentication. OAuth token issuance/storage is intentionally kept outside the API adapter so a later workspace credential service can supply the correct tenant token.
- Added contact lookup by normalized email and company lookup by normalized domain using HubSpot CRM v3 search endpoints.
- Added contact/company create and update methods. Every write requires explicit `confirm_write=True`; property names are allowlisted, scalar values are bounded, and object IDs are validated before URL construction.
- HTTP handling rejects redirects, verifies TLS, bounds response size/time, closes responses, sanitizes errors, and exposes bounded Retry-After metadata for 429 handling. No access token is persisted or logged by this client.
- Added `tests/test_hubspot_client.py` for API request contracts, validation, explicit write confirmation, redirect/network/HTTP handling, response bounds, and secret non-disclosure; added it to Windows CI.
- CI validation is pending on the latest branch-head run. No live HubSpot credentials, OAuth install flow, token vault, associations, webhooks, bidirectional sync, or HubSpot acceptance test are included yet.
- OAuth follow-up must use HubSpot's current date-versioned OAuth endpoints rather than the legacy v1 token API; token exchange/refresh and workspace-scoped encrypted persistence remain the next separate milestone.


## HubSpot OAuth v3 and encrypted workspace credentials (2026-12-15)

- Added `agent/hubspot_oauth.py` with the current date-versioned HubSpot OAuth token endpoint (`/oauth/2026-03/token`), authorization-code exchange, and refresh-token exchange using HTTPS form-encoded POST bodies. The legacy OAuth v1 token endpoint is not used.
- Authorization URLs use a cryptographically random state nonce, a configured HTTPS redirect URI, and an explicit OAuth scope allowlist. Pending state is persisted encrypted, expires after 10 minutes, is single-use, and is bound to the initiating workspace and actor.
- Added `HubSpotCredentialStore` with encrypted persistence through the existing authenticated data-protection layer. Credentials are keyed by workspace, and every connect/read/disconnect operation requires the trusted workspace authorization callback. Token refresh persists the latest refresh token returned by HubSpot.
- Credential read/modify/write operations use a process-local mutex plus an OS file lock. OAuth HTTP calls reject redirects, verify TLS, bound timeout and response size, and sanitize network/provider errors. Token values are never included in public metadata or error messages.
- Added `tests/test_hubspot_oauth.py` for OAuth URL/state, redirect validation, form-body contracts, token refresh/rotation, response bounds, secret non-disclosure, encrypted storage, workspace isolation, authorization enforcement, and corrupt-store failure. Added the suite to Windows CI.
- Validation is pending the latest branch-head CI. No live HubSpot app credentials or portal were available; no live OAuth install has been exercised.
- Remaining integration work: wire the OAuth service to the application's verified identity/RBAC and admin UI; implement token revocation/disconnect against HubSpot's current revoke endpoint; add distributed refresh coordination for multi-host deployments; implement contact/company association and bidirectional sync, webhook signature verification, and live provider acceptance. The current file lock coordinates processes sharing one local filesystem only; it is not a distributed lock.


- CI run #898 (run ID 49485088611, head `8eb147b6950da5a99ed55ce7aa8ec4bfda5d56e9`) completed with Windows Python regression tests at 640 passed / 2 failed; Flutter Analyze/tests, Android APK, and unsigned iOS Simulator build all passed. Both failures were isolated to the new OAuth tests: one test passed a directory rather than a credential-file path on Windows, and another expected a truncated fixture refresh token.
- Corrected the test helper to normalize directory paths to a credential filename and corrected the refresh-token assertion to match the actual fixture value. Commit: `c72cb32f2916d324b577fd46803f2bda85a90e4f`. New branch-head CI is required; do not mark OAuth tests validated until it passes.


## HubSpot workspace CRM synchronization foundation (2026-12-15)

- CI run #900 (run ID 49488839098, head `3e97b4e47f9194e3e723878eed4bcff53656b8b4`) passed: Windows Python regression suite, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation. This validates the prior OAuth corrections; it does not validate the newer sync commits below.
- Added `agent/hubspot_crm_sync.py` to push workspace-scoped local CRM companies and contacts into the connected HubSpot portal.
- Sync checks `crm.hubspot.sync` authorization before retrieving credentials or contacting HubSpot. OAuth tokens are obtained from the encrypted workspace credential store; the sync service does not persist or log them.
- Default execution is read-only preview. Create/update/association operations require `confirm_write=True`. Each invocation is bounded to 100 companies and 250 contacts; deferred records are counted for a later run.
- Companies are matched by normalized domain and contacts by normalized email. More than one match, or a malformed remote ID, is treated as ambiguous and skipped; no automatic duplicate selection or guessed relationship is made.
- Contact-company association uses HubSpot CRM Associations v4: the service reads the portal's association labels and only uses the single HubSpot-defined unlabeled association type. It fails closed if that type is missing or ambiguous.
- Added client and service tests for association API request shape, explicit write approval, read-only preview, create/update, duplicate ambiguity, workspace authorization ordering, invalid association metadata, missing identities, resource cleanup, and per-run bounds. Added the suite to Windows CI.
- New sync implementation commits are pending CI validation. No live HubSpot app credentials or portal were available, so provider acceptance is not claimed.
- This is a one-way local-CRM-to-HubSpot push foundation, not bidirectional sync. Remote object IDs are resolved by provider search on each run rather than persisted locally. Partial provider writes are not transactional; retries are designed to re-resolve by email/domain. OAuth revocation, webhook signature verification, distributed refresh locking, verified application RBAC/UI wiring, retry queue/backoff, conflict-resolution policy, and live provider acceptance remain outstanding.


## HubSpot OAuth remote revocation and safe disconnect (2026-12-15)

- CI run #909 (run ID 49495987311, head `fe7f18224c6b52d38fcce94cdbb03ebb3f07e6ee`) passed: Windows Python regression suite, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation. This validates the HubSpot CRM sync foundation and its included tests.
- Added `HubSpotOAuthClient.revoke` using HubSpot's date-versioned `POST /oauth/2026-03/token/revoke` endpoint. Client credentials, refresh token, and `token_type_hint=refresh_token` are sent in the form-encoded request body, never in the URL.
- Changed workspace disconnect to require the configured OAuth client and revoke the remote refresh token before deleting the encrypted local credential record. If remote revocation fails, local credentials are retained so disconnect can be retried; the operation does not silently perform local-only deletion.
- The disconnect operation re-checks workspace authorization after remote revocation and verifies the stored refresh token has not changed before deleting the workspace record. The shared local OS file lock prevents another process using the same filesystem from refreshing that credential concurrently during disconnect.
- Added tests for revocation request shape, response cleanup, workspace-scoped disconnect, and retention of local credentials when provider revocation fails.
- Implementation and tests are committed after CI #909 and require a new branch-head CI run. No live HubSpot portal/app credentials were available; provider acceptance remains unverified.
- Operational limitation: the credential-store lock is local-filesystem coordination, not a distributed lock. The network revocation request occurs while that lock is held to serialize disconnect against refresh; this may delay other credential-store operations sharing the same file. A distributed credential/refresh coordinator remains outstanding.

## Mobile disconnect-recovery lifecycle regression coverage (2026-12-15)

- CI run #912 (run ID 49501773631, head `cb2ddbe5ac4d0d353adb0eb8c640483436632801`) completed successfully: Windows Python regression tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation all passed. Release publishing was skipped as expected for a non-tag event.
- Added a focused Flutter regression verifying that a recovered peer can later enter a new disconnect grace window, alongside cancellation, single-expiry, permanent disposal, and invalid-duration coverage.
- The expanded mobile lifecycle test suite is committed for the next branch-head CI run; its validation is pending. This tests the extracted disconnect-recovery policy, not a live WebRTC device/network reconnect.

## CI #913 and authenticated ICE restart protocol specification (2026-12-15)

- CI run #913 (run ID 49505344059, head `3dc35780e176db14d46729952454ae0958ffbeb0`) completed successfully: Windows Python regression tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator validation all passed. Release publishing was skipped as expected for a non-tag event.
- The added `RemoteDisconnectRecovery` regression suite is therefore CI-validated. It verifies grace-window cancellation, one-shot expiry, a fresh grace window after recovery, disposal, and invalid duration. It does not simulate live WebRTC reconnection.
- Added `docs/REMOTE_ICE_RESTART_PROTOCOL.md` specifying generation-bound signed offers/answers/candidates, single-pending-negotiation state, stale-message rejection, authorization rechecks, bounded candidate queues, timeout/failure behavior, and runtime/deployment acceptance gates.
- This is a protocol specification only. ICE restart/reconnect is not implemented or enabled. The next implementation step is to verify the pinned Flutter WebRTC and aiortc runtimes' ICE-restart semantics, then add generation-bound signaling and deterministic tests without weakening the existing fail-closed lifecycle.

## Runtime compatibility verification (2026-12-15)

- Verified the pinned mobile dependency `flutter_webrtc ^1.7.0`: its documented `RTCPeerConnection.restartIce()` API requests fresh ICE gathering; the next offer is expected to carry replacement ICE credentials. The plugin's 1.7.0 release notes are at https://pub.dev/packages/flutter_webrtc/changelog.
- Verified the pinned desktop dependency `aiortc==1.17.2` against its tagged source. `RTCPeerConnection.createOffer()` accepts no ICE-restart options and the class exposes no `restartIce()` API. Its `RTCIceGatherer.gather()` only gathers while the gatherer is in the `new` state, and `RTCIceTransport.start()` creates a one-time start event and does not restart an already-started transport. See https://github.com/aiortc/aiortc/blob/1.17.2/src/aiortc/rtcpeerconnection.py and https://github.com/aiortc/aiortc/blob/1.17.2/src/aiortc/rtcicetransport.py.
- Result: the current Flutter side has a restart API, but the pinned aiortc desktop side does not provide a supported ICE-restart lifecycle. Generation-bound signaling alone cannot make the desktop ICE agent restart. Do not implement a fake restart by reusing SDP, mutating private aiortc internals, or silently replacing the peer connection while claiming continuity.
- Next technical decision: evaluate a maintained desktop WebRTC runtime with explicit ICE-restart support or a reviewed upstream aiortc implementation; prototype a real two-peer restart test before integrating generation state. Until then, keep the current 8-second bounded disconnect cleanup and mark automatic ICE restart as blocked by runtime capability.
- Current PR #92 head `dd5f08856c8240742c06c97cf879bd3415eb89ad` has green CI run 49507616435: Windows Python tests, Flutter Analyze/tests, Android APK, and unsigned iOS Simulator build all succeeded. GitHub Release publishing was skipped as expected for a non-tag run. This validates the current branch head, not live TURN or separate-NAT acceptance.

## Keycloak OIDC verified-actor foundation (2026-12-15)

- Added a provider-neutral, Keycloak-compatible OIDC JWT verifier for the API boundary. It accepts only RS256 signatures backed by an issuer-origin HTTPS JWKS endpoint, enforces exact issuer/audience, required subject/issued-at/expiry claims, bounded clock skew and token lifetime, and rejects duplicate JSON keys, non-canonical base64url, unknown key IDs, unsupported token headers, redirects, oversized JWKS responses, and weak RSA keys.
- JWKS caching is bounded and an unknown key ID triggers one refresh; stale keys are not used after fetch failure. The default fetcher uses the platform TLS trust store and rejects redirects. Tests inject a deterministic JWKS loader and clock.
- Returns a minimal immutable verified actor (issuer, subject, and optional verified email/display name). It intentionally does not trust workspace IDs, roles, permissions, or approval claims from the token; those must be resolved by the application authorization store.
- Added contract/security tests for valid tokens, invalid signatures, algorithm confusion, issuer/audience/expiry/not-before/issued-at failures, key rotation, duplicate keys, malformed JWKS, weak keys, and invalid configuration. Added the suite to Windows CI.
- This is an identity-verification primitive only. It is not yet wired to Keycloak deployment/configuration, workspace membership/RBAC, approval records, scanner admission, or admin UI. Live issuer/JWKS acceptance remains blocked until owner-provided Keycloak configuration is available.
- Branch-head CI is pending; do not mark this milestone validated until Windows Python, Flutter Analyze/tests, Android, and iOS Simulator jobs pass.


## Human Bearer authentication API boundary (2026-12-15)

- Added a separate human Bearer-token authentication dependency in `mobile_api/human_auth.py`; it is intentionally independent from paired mobile-device credentials and remote-session tickets.
- OIDC issuer, audience, and same-origin JWKS URI are read from protected environment configuration. Missing or invalid configuration returns HTTP 503; malformed, invalid, expired, or unverifiable Bearer tokens return a normalized HTTP 401 with a Bearer challenge.
- Added `GET /identity/me` as the first API route using the verifier. It returns only the verified issuer, subject, verified email, and display name. Token-supplied workspace, roles, groups, permissions, and approval claims are not returned or trusted.
- Added focused tests for missing/malformed/oversized Bearer headers, missing/invalid OIDC configuration, verified actor projection, and normalized token rejection. Added the tests to Windows CI.
- This is an authenticated identity endpoint, not a login/session implementation. Authorization-code login, state/nonce/PKCE callback validation, encrypted refresh-token storage, logout/revocation, workspace membership, RBAC, approval records, and scanner admission remain separate milestones. Existing mobile routes and WebSocket authentication are unchanged.
- CI #917 (run ID 49564057706, head `b721d8cb0810ae3116e4ecf82964c9a009f6eecf`) completed with Windows Python tests passing. Flutter Analyze and all 66 Flutter tests passed. Android APK packaging failed while Maven Central returned HTTP 429 for Kotlin artifacts; the iOS job was cancelled after the workflow failure. Treat the OIDC verifier as Python-validated, but the full cross-platform CI gate remains open.
- Human Bearer API integration and its new tests are committed for branch-head validation; do not mark this milestone complete until the new Windows test suite and the full mobile CI jobs pass.

## Human workspace directory and RBAC foundation (2026-12-16)

- Added `security/workspace_authorization.py`, a separate encrypted workspace directory keyed by the verified OIDC issuer + subject (hashed for internal actor keys). Workspace creation grants the creator owner membership; roles are resolved only from the encrypted server-side store, never from token claims or request payloads.
- Added explicit owner/admin/security_admin/operator/viewer permission matrices for workspace administration, security approvals, scanner jobs, CRM, and marketing. Unknown permissions, missing membership, revoked membership, malformed identity, and store corruption deny access.
- Added workspace member add/revoke/list operations, last-owner protection, bounded audit records, AES-GCM encrypted-at-rest persistence, symlink checks, bounded store size, and OS process locking for updates.
- Added focused tests for encryption, identity binding, role permissions, cross-workspace isolation, revocation, role escalation rejection, last-owner protection, audit/member visibility, and tamper failure. Added the suite to Windows CI.
- This is the authorization-store foundation only. The human login/callback/session flow, API administration endpoints/UI, explicit approval ledger, scanner admission/isolated scanner workers, and wiring CRM/marketing/scanner operations to this authority are not yet complete. Existing mobile-device RBAC remains separate. No scanner implementation was found in the current repository tree; scanner capability must be introduced as a separately isolated subsystem rather than inferred from plugin workers.
- CI validation is pending for this commit; no release gate is marked complete.

## Workspace RBAC CI correction (2026-12-16)

- First CI run for the workspace RBAC commit: Windows Python regression suite reported 685 passed / 2 failed; Flutter Analyze/tests, Android APK, and iOS Simulator validation passed.
- Both failures were test expectation defects, not runtime authorization bypasses: owner promotion is intentionally rejected as invalid input (`ValueError`), and the viewer role intentionally includes `workspace.members.read`. Updated the tests to assert the documented role contract and verify that an operator without member-read permission is denied.
- Re-run full CI before treating this foundation as validated. No application behavior was relaxed to make tests pass.


## Encrypted workspace approval ledger (2026-12-21)

- Added `security/approval_ledger.py`, an encrypted, bounded, OS-file-locked ledger for workspace-scoped human approvals. Approval records persist no raw target value; they retain a SHA-256 target fingerprint and an explicit workspace/action/permission scope.
- Approval requests require a currently authorized workspace member and a valid action permission. Expiry is bounded to 60–3600 seconds; the number of distinct required approvers is bounded to 1–3 (default two).
- Every approval/rejection and consumption re-checks current workspace RBAC. The requester cannot approve or reject their own request; one actor cannot decide twice; rejection is terminal; revoked approvers lose decision rights immediately.
- Consumption is one-time and requires an exact workspace, action, target, and current requested permission match. Expired, pending, rejected, mismatched, or already-consumed records fail closed.
- Added tests for two-person approval, self-approval prevention, exact scope/target binding, terminal rejection, revoked approver denial, encrypted persistence/tamper failure, and request bounds. Added the suite to Windows CI.
- This is a ledger foundation, not yet an application approval API/UI or scanner admission gate. No scanner job can be submitted through this ledger alone; the next milestone must create a fail-closed scanner admission boundary that consumes an approval immediately before enqueueing an isolated job. CRM/marketing write/send operations are not yet wired to this ledger.
- The workspace RBAC foundation was validated by CI run #920 (run ID 49813414846, commit `782ded0c7432d4399d6efb4c7ac52cc494a21d51`): Windows Python tests, Flutter Analyze/tests, Android APK build, and unsigned iOS Simulator build all passed.
- Approval ledger implementation, tests, and CI workflow inclusion are committed on the active PR branch. Branch-head CI validation is pending; do not mark this milestone validated until the full workflow succeeds.


## Scanner admission and isolated worker boundary (2026-12-21)

- CI run #924 (run ID 50814131065, commit `787b38051eeeefd86e0bdb621f2c207c0cdff877`) passed all three validation jobs: Windows Python, Flutter Analyze/tests + Android APK, and unsigned iOS Simulator. The encrypted workspace approval ledger is now CI-validated.
- Added `security/scanner_admission.py`: registered scanner definitions are immutable by SHA-256; source changes, unknown scanner IDs, invalid targets, missing workspace permission, missing approval, and unconsumed/incorrectly scoped approval all fail closed.
- Scanner job admission consumes a one-time approval for exact action `scanner.scan.execute` and target before persisting the job. A queue-write failure can waste an approval but cannot enqueue an unapproved job. Jobs and target paths are encrypted at rest; public job views omit raw targets and identity fields.
- Added an encrypted, bounded queue with OS process locking, job status/read authorization, worker leases, lease-expiry recovery, bounded JSON results, and a second workspace RBAC check immediately before execution. If the submitter's membership is revoked before execution, the job is cancelled.
- Added an AppContainer executor adapter using the existing Windows no-capability AppContainer plugin runner. It only requests the existing read-only filesystem broker capability, applies the scanner definition's timeout, and has no same-user fallback. Non-Windows execution fails closed for this executor.
- Added regression tests for two-person approval consumption, one-time use, encrypted queue persistence, unknown/tampered scanner definitions, missing isolation, rejection of a same-user executor, and revoked submitter cancellation. Added the tests to Windows CI.
- Important boundary: this milestone provides the admission/dispatch framework and a secure AppContainer adapter, not a production scanner engine or default scanner definition. An operator-provisioned scanner plugin and its allowed read roots/policy must be configured before real scans can run. Scanner admin APIs/UI, scan-result schema/retention, and CRM/marketing action approval wiring remain outstanding.
- Scanner admission and isolated worker boundary is validated by CI run #929 (run ID `50819267694`, attempt 2, commit `be3b41d4f0ab3777942e54eaead5e89f13dc452a`): Windows Python regression tests, Flutter Analyze/tests + Android APK, and unsigned iOS Simulator validation all passed. Release publishing was skipped as expected for a pull-request run.


## Scanner admission CI validation and next milestone (2026-12-22)

- CI run #929 (run ID `50819267694`, attempt 2) completed successfully for branch head `be3b41d4f0ab3777942e54eaead5e89f13dc452a`. Windows Python regression tests, Flutter Analyze/tests + Android APK, and unsigned iOS Simulator validation all passed. Release publishing was skipped as expected for a pull-request run.
- Scanner admission, encrypted job queue, one-time approval consumption, AppContainer executor boundary, and the associated regression tests are now CI-validated. This does not mean a production scanner engine, configured scanner definition, or scanner admin UI exists; those remain outstanding.
- PR #92 remains open and draft; no merge or deployment was performed.
- Next milestone selected: implement the human OIDC authorization-code login/session lifecycle. Scope begins with a repository audit of the existing API/auth boundaries, then a minimal provider-neutral authorization-code + state/nonce/PKCE flow with strict callback validation and encrypted server-side session/refresh-token storage only where supported by the current application architecture. Logout/revocation and focused tests are included. Do not trust workspace/role claims from tokens, expose refresh tokens to clients, or weaken existing Bearer verification. If an essential deployment contract (for example, redirect URI/client configuration or a secure session-cookie policy) is absent, implement only the safe configurable foundation and document the deployment acceptance dependency rather than guessing.




## OIDC authorization-code exchange and nonce verification (2026-12-22)

- Added `security/oidc_token_exchange.py` for the server-side authorization-code exchange. It sends the PKCE verifier, configured client ID and optional client secret over HTTPS using a POST form body.
- The token endpoint must share the configured issuer origin. Redirects are disabled; response status, content type, size, JSON duplicate properties, ID/access/refresh token bounds, token type, and expiry are validated. Tokens are returned only to the trusted server-side caller and are never logged or exposed by this module.
- Extended the existing RS256 ID-token verifier with optional constant-time expected-nonce validation. A login callback must pass the nonce retrieved from its one-time state transaction; missing or mismatched nonce is rejected.
- Added focused exchange tests for PKCE/client fields, optional confidential-client secret, malformed/oversized responses, invalid expiry/token type, and unsafe inputs. Added them to the Windows CI suite. The exchange is additionally pinned to the exact configured HTTPS redirect URI; it cannot be overridden by callback input. Added ID-token nonce match/mismatch/missing-claim tests to the existing verifier suite.
- This milestone adds the secure code-exchange and nonce-validation primitives, not an interactive browser session. Login/callback HTTP routes, encrypted refresh-token/session persistence, secure cookie lifecycle, token refresh, logout/revocation, and end-to-end provider validation remain outstanding. Do not advertise browser login as available until those are implemented and CI-validated.
- The underlying authorization-transaction foundation passed CI run #50985148251 (head `4c3771a24618d499fd141480eeabdcd60664f8c4`): Windows Python, Flutter/Android, and unsigned iOS jobs passed. The first CI run for this exchange/nonce milestone, #51014721612 (head `65d0b8321ac20c673819e489e2d0ee725a6245d5`), passed Flutter/Android and unsigned iOS but failed one Python test (723 passed, 1 failed): `security/oidc.py` used `hmac.compare_digest` without importing `hmac`. Added the missing import in commit `735f4d179f10d7faaba795c4efa6d76fdb6eacdd`. The corrected branch-head CI result is pending; do not mark this milestone validated or start the following milestone until it passes.

## OIDC authorization-code transaction foundation (2026-12-22)

- Started the next security milestone after scanner admission CI #929 passed on attempt 2.
- Added `security/oidc_login.py` with strict HTTPS/issuer-origin/client/redirect/scope/TTL configuration validation and a bounded, expiring, process-local authorization transaction store.
- Authorization requests use response_type=code, opaque state, nonce, and PKCE S256. The raw state is returned only to the initiating caller; the store retains only its SHA-256 digest plus the nonce and verifier required by the backend callback.
- Callback processing requires exactly one authorization code or provider error, validates bounded printable code input, consumes state exactly once, rejects unknown/expired/replayed state, and consumes state on provider denial. Pending transactions are bounded and restart-invalidated.
- Added regression tests for S256 challenge construction, nonce/state binding, one-time callback consumption, callback error handling, replay, expiry, capacity, and unsafe configuration. Added the suite to the Windows CI command.
- Scope limitation: this is a transaction primitive only. It does not yet expose login/callback HTTP routes, exchange authorization codes, validate the returned ID-token nonce, persist encrypted refresh tokens, issue secure browser sessions, or implement logout/revocation. Do not advertise interactive login as available. Those are the next integration steps.
- Branch-head CI validation for this new transaction module and tests is pending. The scanner admission milestone remains validated by CI #929 attempt 2.


## Encrypted OIDC browser-session storage foundation (2026-12-22)

- After corrected CI run #51019061665 passed on the exact PR head, implemented encrypted server-side browser-session persistence. The milestone is now CI-validated by run #51031381795 (commit `d13d529fd41d271ba997bd3ca4800ef9036b9afe`): Windows Python, Flutter/Android, and unsigned iOS Simulator jobs all passed.
- Added `security/oidc_sessions.py`: opaque high-entropy session cookie values are returned once while only their SHA-256 digests are persisted. Session records (verified issuer/subject, optional profile fields, refresh token, creation time and expiry) are encrypted with the existing authenticated local data-protection layer.
- Added bounded storage (10,000 sessions / 8 MiB), 12-hour maximum lifetime, strict record validation, expiry pruning, symlink checks, atomic writes, and cross-process OS file locking. Corrupt or unavailable encrypted storage fails closed. Logout can revoke a single opaque session ID; no token is exposed by this storage API except to trusted server-side callers.
- Added regression tests for encrypted-at-rest storage, absence of raw cookie/identity/refresh-token bytes in the file, recreation persistence, revocation, expiry, bounds, and tamper failure. Added the suite to the Windows CI security regression command.
- This is storage foundation only; browser login/callback routes, cookie issuance/clearing policy, refresh-token rotation/provider revocation, CSRF/origin protection, and end-to-end Keycloak validation are not yet implemented. Do not advertise interactive browser login as available.
- PR #92 remains open/draft; no merge or deployment.

### Next milestone
Implement the FastAPI OIDC login/callback/session/logout routes on top of the transaction, token-exchange, verifier and encrypted session-store primitives. Use a fixed HTTPS redirect URI and Secure/HttpOnly/SameSite cookie policy, reject cross-origin state-changing requests, bind callback state to the initiating browser where feasible, and preserve existing Bearer authentication. Do not expose ID/access/refresh tokens to browser responses. Add focused route tests before CI validation.


## FastAPI OIDC browser login and session lifecycle (2026-12-22)

- Started only after encrypted session storage passed all three CI jobs in run #51031381795 on commit `d13d529fd41d271ba997bd3ca4800ef9036b9afe`.
- Added `mobile_api/oidc_browser.py` and included its router in the existing FastAPI app:
  - `GET /identity/login` validates explicit OIDC configuration and redirects to the provider using the existing state/nonce/PKCE transaction.
  - The login flow cookie is random, short-lived, Secure, HttpOnly, SameSite=Lax, scoped to `/identity`; callback state is additionally bound to this initiating browser cookie.
  - `GET /identity/callback` rejects duplicate/missing parameters, consumes state once, exchanges the code with PKCE, verifies the RS256 ID token and expected nonce, then persists the verified actor and refresh token in encrypted server-side storage.
  - `GET /identity/session` returns verified actor identity only. `POST /identity/logout` checks the exact configured HTTPS Origin, revokes the local server-side session, and clears the Secure/HttpOnly cookie.
  - Browser responses never contain ID/access/refresh tokens. Responses use no-store/no-referrer policy. Existing Bearer `/identity/me` behavior is untouched.
- Added focused FastAPI route tests for redirect/PKCE, cookie attributes, browser-binding enforcement, token non-disclosure, session retrieval, logout/revocation, cross-origin logout rejection, and duplicate callback parameters. Included them in Windows CI.
- Deployment contract: set `VOICEASSISTANT_OIDC_ISSUER`, `VOICEASSISTANT_OIDC_CLIENT_ID`, `VOICEASSISTANT_OIDC_AUTHORIZATION_ENDPOINT`, `VOICEASSISTANT_OIDC_TOKEN_ENDPOINT`, `VOICEASSISTANT_OIDC_REDIRECT_URI`, and `VOICEASSISTANT_OIDC_JWKS_URI`; optionally set `VOICEASSISTANT_OIDC_CLIENT_SECRET`, `VOICEASSISTANT_OIDC_SESSION_COOKIE`, and `VOICEASSISTANT_OIDC_FLOW_COOKIE`. All endpoints/redirect/JWKS must be HTTPS and authorization/token/JWKS endpoints must share the issuer origin. The registered provider redirect URI must exactly match the configured URI. The server's data-protection key must be provisioned and durable across restarts.
- Operational limitation: pending authorization transactions are process-local, so run one API worker/replica until a shared transaction store is implemented. Logout revokes the local session only; provider refresh-token rotation/revocation, refresh flow, back-channel logout, session renewal, and live Keycloak tenant validation remain outstanding. Do not claim provider-side logout or production SSO validation.
- Branch-head CI for this route integration is pending; do not mark the browser-login milestone complete until all required jobs pass. PR #92 remains open/draft; no merge or deployment.

### Next milestone
Implement refresh-token renewal and provider revocation/logout with bounded HTTPS requests, token rotation persistence, replay-safe session updates, and focused tests. First inspect provider support and define failure semantics; keep local logout fail-closed if durable revocation cannot be committed.


## Master-plan reconciliation and completed/remaining audit (2026-12-22)

### Source-of-truth clarification

- The exact file `MASTER_IMPLEMENTATION_PLAN.md` is not present in the active branch tree, the repository default branch search, or the supplied `voice_assistant.zip` (the uploaded ZIP is an older 12 November snapshot and contains neither the current plan nor current progress file).
- The repository's authoritative current scope document is `DECEMBER_2026_COMPLETION_PLAN.md` (31 December 2026 release-candidate target). This audit uses that document together with the live branch tree and this progress file. Do not treat the missing `MASTER_IMPLEMENTATION_PLAN.md` as reviewed.
- Plan sections A/B/C below map to Remote connectivity, Identity/authorization/scanner admission, and Sales & Marketing respectively. Status means code/test evidence in the branch; live provider/infrastructure gates remain separate.

### Completed or substantially implemented

#### A. Remote connectivity and secure command channel

- Authenticated remote-session tickets, signed signaling relay, device/session binding, rate limits, expiry/revocation checks, and authenticated ICE configuration endpoint.
- Coturn deployment scaffold, strict config validation, bounded device-bound short-lived TURN credentials, and deployment documentation.
- Mobile Flutter WebRTC offerer/DataChannel transport and desktop aiortc peer/signaling attachment.
- Signed X25519 handshake and AES-256-GCM directional framing integrated into DataChannel, including encrypted finish/ack exchange, replay protection, serialized message processing, timeout, and bounded disconnect cleanup.
- Deterministic in-process peer/crypto/handshake and lifecycle regression coverage exists in CI history.
- **Not a production connectivity completion:** current code has no proven ICE restart because pinned aiortc 1.17.2 lacks a supported restart API. The 8-second disconnect cleanup is not automatic reconnection.

#### B. Identity, authorization, and scanner admission

- Strict RS256 OIDC/JWKS verified-actor primitive and separate human Bearer API authentication boundary.
- Encrypted workspace directory with server-side owner/admin/security_admin/operator/viewer permission matrices, membership revocation, audit history, and fail-closed authorization.
- Encrypted, bounded, one-time human approval ledger with distinct-approver and exact action/target binding.
- Scanner admission/queue foundation consumes exact approval before enqueue, rechecks workspace RBAC before execution, encrypts job data, and supports leases/recovery.
- Windows AppContainer scanner executor adapter fails closed without isolation; no same-user fallback.
- OIDC authorization-code transaction, PKCE S256, state/nonce, token exchange, ID-token nonce verification, encrypted server-side session store, and FastAPI login/callback/session/logout routes have been implemented.
- **Current browser-login integration is awaiting full branch-head CI #943.** Do not mark it complete until the iOS Simulator job also passes.

#### C. Sales & Marketing foundations

- Encrypted workspace-scoped CRM store for companies, contacts, leads, duplicate identities, and deterministic explainable lead qualification factors.
- Apollo API-key adapter with bounded discovery/enrichment calls and opt-in credit spending; bounded preview/import workflow validates fresh selected person IDs and imports only records with valid email.
- HubSpot CRM API adapter with bounded safe requests and explicit write confirmation.
- HubSpot OAuth authorization-code/refresh token handling and encrypted workspace credential store; token rotation persistence and remote refresh-token revocation/safe disconnect have code and contract tests.
- HubSpot sync service can preview or explicitly push local companies/contacts to HubSpot, with duplicate ambiguity handling and safe association lookup. This is one-way local-to-HubSpot sync, not bidirectional synchronization.
- Automated unit/contract tests and workspace isolation tests exist for the implemented foundations. Live Apollo and HubSpot portal acceptance has not been performed because credentials/portal configuration are not available.

### Remaining work against DECEMBER_2026_COMPLETION_PLAN.md

#### A. Remote connectivity — incomplete release gate

1. ICE restart/renegotiation/reconnect: blocked by the pinned desktop aiortc runtime's missing supported ICE-restart API; evaluate a maintained runtime or reviewed alternative and prove a two-peer restart before implementing generation-bound signaling.
2. TURN credential refresh and robust session-expiry/revocation propagation through active peer/data-channel lifecycle need end-to-end verification.
3. Provision Coturn public host/IP, DNS, TLS, firewall/relay ports, and protected shared secret; run live allocation checks.
4. Run real Windows desktop + physical mobile tests across independent networks, including forced TURN. No separate-NAT/forced-relay acceptance evidence exists.

#### B. Identity, authorization, scanner — incomplete release gate

1. Configure and validate a real Keycloak issuer/client/redirect/JWKS deployment; run end-to-end login and token lifecycle acceptance.
2. Add token refresh/rotation and provider-side revocation/back-channel logout; current OIDC logout only revokes the local session. Pending login transactions are process-local, so multi-worker deployment needs a shared transaction store.
3. Wire verified human identity and workspace RBAC to all protected API operations; add workspace/member/role administration APIs and admin UI. A permission store is not proof that every feature uses it.
4. Wire approval ledger checks to CRM/marketing writes, campaign scheduling/sending, and all other sensitive actions.
5. Add a real scanner engine/default scanner definition, operator registration/admin APIs/UI, scan-result schema/retention, and operational policies. Current AppContainer adapter is an isolation boundary, not a production scanner product.

#### C. Sales & Marketing — incomplete release gate

1. Complete Apollo live authentication/provider acceptance, configurable filters, enrichment policy, retries/rate-limit handling, durable import jobs, and CRM/UI wiring.
2. Complete HubSpot live OAuth/provider acceptance and application identity/RBAC wiring.
3. Implement true bidirectional HubSpot synchronization: inbound changes/webhooks with signature verification, field mapping, conflict policy, idempotency, retry/backoff/dead-letter handling, and persisted external-ID mappings.
4. Implement campaign create/draft/review/approval/schedule/execute lifecycle with durable execution ledger and audit. Existing `plugins/campaign_launch_skill.py` only reports a fixed web-search/checklist plan; it is not a functional campaign engine and must not be counted as completed marketing automation.
5. Implement follow-up task generation/execution, unsubscribe and suppression list enforcement at the final send boundary, and tests proving suppressed contacts cannot receive campaigns.
6. Implement sales pipeline, revenue attribution, campaign and marketing analytics reconciled against CRM/provider source records.
7. Add user-facing CRM/marketing UI and API routes, workspace/RBAC/approval wiring, and full workflow end-to-end tests.
8. Complete the ten-item Sales & Marketing release gate with real provider acceptance evidence. Mocked contract tests alone do not satisfy the live integration gate.

### Current CI and branch status at this audit

- OIDC browser route integration commit: `3df9ce24350e15e12d0e1948ce63ab162d511d52`.
- CI run #943 (ID `51036083508`) is not yet complete: Windows Python tests passed; Flutter validation + Android build passed; unsigned iOS Simulator job remains queued. Do not call this run green until all required jobs complete successfully.
- PR #92 remains open/draft; no merge or deployment.
- Next implementation milestone after full CI success: OIDC token refresh/rotation and provider revocation semantics. Before implementation, inspect provider discovery/revocation contracts, session-store concurrency and transaction persistence, then add replay-safe rotation tests. If CI fails, fix that failure first.


## Audit correction and CI retry status (2026-12-22 17:58 +04:00)

- Re-read the complete `DECEMBER_2026_COMPLETION_PLAN.md` (78 lines). Its release gates, not feature-level code presence alone, determine completion.
- Reconfirmed that `MASTER_IMPLEMENTATION_PLAN.md` is absent from the active branch tree and the supplied `voice_assistant.zip`. The December completion plan is the available scope baseline; this audit must not be represented as a review of the missing master plan.
- CI run #944 (ID `51038529920`) on commit `2568c63a9856aa80be7297cefd45e465a2f3c4cc` initially ended `failure` because the unsigned iOS Simulator job was `cancelled`; Windows Python tests and Flutter/Android build both passed. The iOS job was explicitly re-run (job ID `157580465185`); its replacement job is queued. This is not a green CI run.
- The OIDC browser-route milestone and this documentation-only reconciliation remain unvalidated by a complete green CI run. Do not start the next implementation milestone until all required CI jobs pass.
- Current branch remains PR #92 open/draft, not merged, not deployed.


## CI retry update (2026-12-22)

- Rechecked branch-head CI run #945 (ID `51076118155`, commit `f94852bc8ec237e058ae1b3d7f8786782494ad97`). Windows Python tests and Flutter validation/Android build passed; the unsigned iOS Simulator job completed as `cancelled`, so the workflow conclusion is `failure`. Release publishing was skipped as expected.
- Explicitly requested another run of the cancelled iOS job (job ID `157708928192`); GitHub accepted the retry request. Its completion has not yet been verified.
- This confirms the browser OIDC route integration and the audit documentation are not yet validated by a fully successful branch-head CI run. Do not start the next implementation milestone until the iOS job and all other required checks pass.
- PR #92 remains open/draft, unmerged and undeployed. Active branch remains `feature/short-lived-turn-credentials`.


## CI #946 result and retry (2026-12-23)

- Checked workflow run #946 (ID `51080707677`, head `4de9dae2f6889c5a59bc9297ba927b03f9182ff0`): Windows Python tests passed; Flutter validation and Android build passed; unsigned iOS Simulator validation was cancelled. Overall workflow conclusion is `failure` because the iOS job did not complete successfully. Release publishing was skipped.
- Requested a retry of the cancelled iOS job (job ID `157724786549`); GitHub accepted the retry request. Retry completion is not yet verified.
- No application code was changed for this retry. OIDC browser login/session integration and the audit documentation are still not validated by a fully successful all-jobs CI run.
- Do not begin OIDC refresh/revocation or another implementation milestone until all required jobs on the current branch head pass. If the retry is successful, first run/verify complete branch-head CI, including the documentation commit.
- `MASTER_IMPLEMENTATION_PLAN.md` remains absent from the active branch and `main`; `DECEMBER_2026_COMPLETION_PLAN.md` remains the available scope baseline.
- PR #92 remains open/draft, unmerged and undeployed.


## CI and plan reconciliation update (2026-12-24 08:45 +04:00)

### Plan source and audit

- Rechecked `MASTER_IMPLEMENTATION_PLAN.md` on the active implementation branch: GitHub returned 404; it is not present at this branch path. The previously checked `main` branch and supplied legacy `voice_assistant.zip` also did not contain it. Do not describe this as a completed review of that missing file.
- Re-read the available `DECEMBER_2026_COMPLETION_PLAN.md` (78 lines; blob SHA `1cd3dbc23884bd0c1863321efb2af4acd5283b62`) and reconciled its three workstreams against the current implementation evidence recorded above.
- Audit outcome: remote connectivity, identity/authorization/scanner, and Sales & Marketing all have substantial implemented foundations, but none of the three complete production release gates is satisfied. The detailed completed/remaining lists in the 2026-12-22 audit remain applicable, subject to the CI correction below.

### Latest CI evidence

- Current PR head before this documentation update: `73f3033ce31912d552bead8f29adcce9350c8c97`.
- CI #946 (run ID `51080707677`, attempt 3, workflow head SHA `4de9dae2f6889c5a59bc9297ba927b03f9182ff0`) is terminal with conclusion `failure`: Windows Python tests passed; Flutter validation/Android build passed; unsigned iOS Simulator validation was cancelled; release publishing was skipped. This retry did not validate the latest PR head SHA.
- CI #947 (run ID `51351321287`) was triggered for PR head `73f3033ce31912d552bead8f29adcce9350c8c97` and ended `cancelled`; Python, Flutter/Android, and iOS jobs were all cancelled. It is not a successful validation.
- No implementation milestone may start until a fresh full CI run for the then-current branch head passes every required job (Windows Python, Flutter/Android, and unsigned iOS Simulator). The workflow concurrency group cancels in-progress runs for this PR, so do not launch overlapping retries or commits while a run is active.

### Next milestone and guard

- Next planned identity milestone remains OIDC refresh-token renewal/rotation and provider-side revocation/logout, with replay-safe encrypted session updates and focused tests. It is **blocked** pending a fresh full green CI run on the current branch head.
- After this progress update is committed, wait for the newly triggered PR CI to finish. If any required job fails or is cancelled, investigate/fix that CI issue before starting implementation. Do not treat a cancelled iOS job as success.
- PR #92 remains open/draft, unmerged and undeployed. No live Keycloak, Coturn, Apollo, or HubSpot acceptance is claimed.


## OIDC refresh-token rotation and provider revocation (2026-12-24)

- Started only after Gate 0 was satisfied: branch head `ef0edcca5a34bd04ccc131822b9a18e558df32e1` passed a full CI run (run `51511833717`, attempt 2) with Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation all green; GitHub Release was skipped as expected for a non-tag pull-request run.
- Implemented the next identity milestone: OIDC refresh-token renewal/rotation and provider-side revocation/logout with replay-safe encrypted session updates. The verified actor identity is taken from the existing session and is never re-minted from a refreshed token.
- `security/oidc_token_exchange.py`: added `refresh_access_token` (RFC 6749 §6 refresh grant; the ID token is optional; rotation-aware) and `revoke_refresh_token` (RFC 7009; requires a configured HTTPS revocation endpoint sharing the issuer origin; a successful revocation returns HTTP 200, and any redirect/error status fails closed). Added an optional `revocation_endpoint` to `OIDCTokenEndpointConfiguration` with strict HTTPS + issuer-origin validation. Factored the no-redirect opener and POST path into shared helpers reused by the authorization-code exchange; its behavior is unchanged.
- `security/oidc_sessions.py`: added `rotate_refresh_token`, an atomic compare-and-swap under the existing OS file lock. The caller must present the currently stored refresh token; a mismatch means the token was already rotated (concurrent refresh or a replayed/stolen token), so the session is revoked and `OIDCSessionReuseError` is raised (fail-closed reuse detection). Expiry slides forward but never past the fixed absolute session lifetime measured from creation.
- `security/oidc_refresh.py` (new): a fail-closed service composing provider refresh with atomic session rotation. A provider refusal (`invalid_grant`, expired/rotated-away token) or detected reuse revokes the local session and signals `OIDCReauthenticationRequired`. Non-rotating providers that omit a new refresh token keep the current one. `revoke_browser_session` performs provider revocation before local deletion when a revocation endpoint is configured, so a failed logout can be retried rather than silently degrading to local-only deletion.
- `mobile_api/oidc_browser.py`: added `POST /identity/refresh` (same-origin enforced like logout; slides the session and re-sets the Secure/HttpOnly cookie; `401` + cookie clear when re-authentication is required; `503` on storage failure; browser receives identity only, never tokens). Logout now performs provider revocation through `revoke_browser_session` and returns `503` without clearing the cookie if provider revocation fails. Added optional `VOICEASSISTANT_OIDC_REVOCATION_ENDPOINT` (HTTPS, issuer-origin); when unset, logout remains local-only as before.
- Tests: added `tests/test_oidc_refresh.py` (refresh-grant request shape and validation, non-rotating provider, revocation request shape/endpoint requirement/non-200 failure, revocation-endpoint origin validation, session rotation slide/absolute-cap/reuse-revoke/expiry, the refresh and revoke services, and the `/identity/refresh` route including cross-origin and re-auth cookie handling). Registered the file in the Windows CI regression command.
- Local verification on Python 3.13 (3.11 unavailable on this machine): the OIDC-family suites passed — `test_oidc_refresh.py`, `test_oidc_token_exchange.py`, `test_oidc_sessions.py`, `test_oidc_browser_api.py`, `test_oidc_identity.py`, `test_oidc_login.py`, `test_human_api_auth.py` = 93 passed, 0 failed. This is a local subset on a newer interpreter; the authoritative gate remains the full Windows/Flutter/Android/iOS branch-head CI run.
- Branch-head CI validation complete: CI run `51518428893` (attempt 1, head `4495cdc32216a8905b67a05e00cb0accfd1acfa1`) passed all required jobs — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation; GitHub Release was skipped as expected for a non-tag pull-request run. This milestone is now CI-validated.
- Limitations: pending authorization transactions and the session store remain process-local, so a shared store is still required before a multi-worker/multi-replica deployment. Live Keycloak issuer/revocation acceptance is unavailable (no owner-provided tenant/credentials) and remains BLOCKED; only standards-compliant local adapter/config/test work is claimed. Back-channel logout, refresh-token reuse telemetry, and automatic background refresh scheduling are not included.
- PR #92 remains open/draft, unmerged and undeployed.


## Workspace RBAC enforcement seam and member-listing routes (2026-12-24)

- Started after head `87e5c55a03845c680662d71e2ce725960a1318ed` passed CI run `51520195772` (all required jobs green). This is the first increment of the API-wide RBAC milestone: a reusable workspace-RBAC enforcement seam plus the first human-identity-protected routes, so every future workspace-scoped route authorizes through one dependency instead of ad-hoc checks.
- `mobile_api/workspace_rbac.py` (new): `require_workspace_permission(permission)` is a FastAPI dependency that authenticates the Bearer human identity (via `human_auth`), then resolves workspace membership and role from the encrypted `WorkspaceAuthorizationStore` — never from token claims — and enforces the permission deny-by-default. Missing workspace, absent/revoked membership, or an insufficient role all return a uniform `403` so a caller cannot enumerate workspaces it cannot access; storage/configuration failures fail closed with `503`. Added `GET /identity/workspaces` (lists only the verified caller's active memberships) and `GET /identity/workspaces/{workspace_id}/members` (requires `workspace.members.read` through the dependency). These are Bearer-authenticated reads; Bearer credentials are not sent cross-site by browsers, so no CSRF/origin check is required (unlike the cookie-based OIDC browser-session routes).
- `mobile_api/server.py`: included `create_workspace_router()` in the FastAPI app alongside the existing identity routes. Existing mobile-device RBAC and pairing/remote routes are unchanged and remain on their separate device-auth model.
- Tests: `tests/test_workspace_rbac.py` — caller-scoped workspace listing, empty listing for a non-member, `401` without a Bearer identity, the role matrix (owner and viewer allowed for `workspace.members.read`, operator denied), non-member and unknown-workspace both returning `403` (no existence leak / IDOR protection), revoked-member denial, and `503` fail-closed when the store is unavailable. Added the suite to the Windows CI regression command.
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_workspace_rbac.py` + `test_workspace_authorization.py` = 16 passed, 0 failed, and `mobile_api.server` imports cleanly with the new router. The authoritative gate remains the full Windows/Flutter/Android/iOS branch-head CI run.
- Scope/limitations: this delivers the enforcement seam and two read routes, not the full API-wide RBAC rollout. Workspace administration routes (create workspace, add/remove member, change role), CRM/scanner/marketing API routes, approval-ledger wiring to sensitive writes, and a request→workspace binding convention for operations whose workspace is not a path parameter remain subsequent milestones. No live Keycloak acceptance is claimed.
- Branch-head CI validation complete: CI run `51522215952` (attempt 2, after an infrastructure-only iOS-runner cancellation on attempt 1) passed all required jobs on head `71a77ab9f3af5c9fb9f6f479bf44e2e6f8fd32a8` — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation. This seam increment is CI-validated. PR #92 remains open/draft, unmerged and undeployed.


## Workspace administration write routes (2026-12-24)

- Built on the RBAC seam above; started after the seam commit `71a77ab9f3af5c9fb9f6f479bf44e2e6f8fd32a8`, whose branch-head CI run `51522215952` is the gate for pushing this increment.
- `mobile_api/workspace_rbac.py`: added three write routes that all authorize through the same seam.
  - `POST /identity/workspaces` — any verified human creates a workspace and becomes its sole owner (the bootstrap path); Bearer-auth only, strict body validation (name 1–120 characters, no unexpected fields).
  - `POST /identity/workspaces/{workspace_id}/members` — add or re-role a member; enforced through `require_workspace_permission("workspace.members.manage")`. The target member's OIDC identity is taken from the JSON body, never the URL, to keep identifiers out of request paths and logs; an invalid role is `400`, and a caller-authorized data conflict is `409`.
  - `DELETE /identity/workspaces/{workspace_id}/members` — revoke a member; same manage permission. The store still refuses to remove the last active owner, surfaced as `409`.
  - Every route keeps deny-by-default (`403` uniform for missing workspace / non-member / insufficient role), fail-closed storage handling (`503`), and validates member identifiers (https issuer, bounded subject) before the store is touched.
- Tests: `tests/test_workspace_rbac.py` extended — create-makes-owner and appears in the caller's listing, create `401` without Bearer, create rejects a blank name and unexpected fields, add-member requires manage (owner allowed, viewer `403`), add rejects a bad role and an insecure issuer, remove revokes and protects the last owner (`409`), and remove requires manage.
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_workspace_rbac.py` + `test_workspace_authorization.py` = 23 passed, 0 failed; the router exposes GET/POST `/identity/workspaces` and GET/POST/DELETE `/identity/workspaces/{workspace_id}/members`, and `mobile_api.server` imports cleanly. The authoritative gate remains the full branch-head CI run.
- Scope/limitations: workspace creation is currently unthrottled per human; a workspace→request binding convention for operations whose workspace is not a path parameter, role-change audit surfacing, and CRM/scanner/approval route protection remain later increments. No live-provider acceptance is claimed.
- Branch-head CI validation complete: CI run `51525573865` (attempt 1) passed all required jobs on head `8034246d32848f2ed62ffefabf69dcef96709f67` — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation. This increment is CI-validated. PR #92 remains open/draft, unmerged and undeployed.


## Approval ledger integration and approval-gated scanner admission (2026-12-24)

- Built on the RBAC seam; adds the multi-person approval workflow over HTTP and the first approval-gated sensitive write.
- `security/approval_ledger.py`: added `list_requests(issuer, subject, workspace_id, state=None)` — authorizes `security.approvals.read` on the named workspace and returns only that workspace's public records (never another workspace's), newest first. No existing control is weakened; the method reuses the ledger's own RBAC check.
- `mobile_api/workspace_rbac.py`: five new routes, each authorizing through the same seam.
  - `POST /identity/workspaces/{workspace_id}/approvals` — open an approval request. Any member may call, but the ledger authorizes the requester for the action's own `required_permission`, so a request can only be raised for an action the requester may itself perform.
  - `GET /identity/workspaces/{workspace_id}/approvals` (optional `?state=`) — list; requires `security.approvals.read`.
  - `GET /identity/workspaces/{workspace_id}/approvals/{request_id}` — read one; requires `security.approvals.read`.
  - `POST /identity/workspaces/{workspace_id}/approvals/{request_id}/decision` — approve/reject; requires `security.approvals.decide`. The ledger forbids self-approval by the requester and a double-decision by an approver.
  - `POST /identity/workspaces/{workspace_id}/scanner/jobs` — the approval-gated sensitive write: requires `scanner.jobs.submit` and consumes a fully approved, scope-bound, one-time approval before the job is queued, so an unapproved scan can never be admitted; `GET .../scanner/jobs/{job_id}` reads status (`scanner.jobs.read`).
  - Added an `_approval_ledger()` singleton and an injectable `_scanner_service()` that is `None` until operator-provisioned (registered scanner definitions and an OS-isolated executor); until then the scanner routes return `503` and never fall open.
- Tests: `tests/test_workspace_rbac.py` extended — create requires the action's own permission (viewer `403`), bad approval count `400`, list requires `approvals.read` (operator `403`) with a bad state filter `400`, unknown request `404`, decide enforces the decide permission and forbids self-approval and a bad decision (`400`) while a second approver reaches `approved`, and the scanner path: full request→approve→submit (queued, target redacted) with one-time consumption (replay `409`), submit without approval `409`, submit without `scanner.jobs.submit` `403`, and an unconfigured service `503`.
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_workspace_rbac.py` + `test_approval_ledger.py` + `test_scanner_admission.py` + `test_workspace_authorization.py` = 44 passed, 0 failed; the router exposes 11 routes and `mobile_api.server` imports cleanly. The authoritative gate remains the full branch-head CI run.
- Scope/limitations: live scanner execution (`run_next`, Windows AppContainer isolation) is not wired to any route and is not claimed validated — it remains desktop-worker/operator territory. CRM and marketing route protection, and a workspace→request binding convention for operations whose workspace is not a path parameter, remain later increments. No live-provider acceptance is claimed.
- Branch-head CI validation complete: CI run `51530349050` (attempt 1) passed all required jobs on head `2357ed01ea3334d48e6237869b52fdc4f7b1fa07` — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation. This increment is CI-validated. PR #92 remains open/draft, unmerged and undeployed.


## CRM route protection on the RBAC seam (2026-12-24)

- Built on the seam; exposes the workspace-scoped CRM store over HTTP with RBAC enforcement, and bridges the actor-id authorization the CRM store requires.
- `security/workspace_authorization.py`: added `authorize_actor(actor_id, workspace_id, permission)` — the identical deny-by-default membership/permission check as `authorize()`, but keyed by an already-computed actor id, for trusted in-process callers (the CRM store's authorization hook) that hold the hashed actor id rather than the raw OIDC claims. No control is weakened.
- `mobile_api/workspace_rbac.py`: an `_crm_store()` singleton wires `SalesCrmStore` with an `authorize_workspace` hook that maps each fine-grained CRM action to the coarse workspace permission (reads → `crm.read`; create/update/delete → `crm.write`) and authorizes it via `authorize_actor`; deny-by-default (an unmapped action is refused). Five routes, each additionally gated at the seam:
  - `GET /identity/workspaces/{workspace_id}/crm/{entity}` (companies|contacts|leads) — `crm.read`.
  - `POST /identity/workspaces/{workspace_id}/crm/companies` | `/contacts` | `/leads` — `crm.write`.
  - `POST /identity/workspaces/{workspace_id}/crm/leads/{lead_id}/qualification` — `crm.write` (re-scores the lead).
  - Errors map faithfully: validation `400`, duplicate `409`, missing record `404`, store failure `503`. The actor id is derived from the verified identity, never trusted from input.
- Tests: `tests/test_workspace_rbac.py` extended — create+list enforce `crm.read`/`crm.write` (viewer read-only, security_admin denied both), the contact→lead lifecycle with deterministic re-scoring, and error mapping (invalid email `400`, unknown contact `400`, duplicate domain `409`, unknown lead `404`, unknown entity `400`).
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_workspace_rbac.py` + `test_sales_crm.py` + `test_workspace_authorization.py` + `test_approval_ledger.py` + `test_scanner_admission.py` = 61 passed, 0 failed; the router exposes 16 routes and `mobile_api.server` imports cleanly. The authoritative gate remains the full branch-head CI run.
- Scope/limitations: marketing has no local workspace-scoped service yet (only a plugin skill and the external HubSpot sync adapter), so `marketing.*` routes are intentionally NOT added — a marketing service must exist first, and no marketing surface is fabricated. CRM provider sync (`crm.sync` / HubSpot, Apollo) performs external network calls and is not wired to a route or claimed validated here. A workspace→request binding convention for operations whose workspace is not a path parameter remains a later increment.
- Branch-head CI validation complete: CI run `51533064976` (attempt 1) passed all required jobs on head `8f87f9453b5aa6c6642a06bae0c631b49e74f0d2` — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation. This increment is CI-validated. PR #92 remains open/draft, unmerged and undeployed.


## Workspace security audit read route (2026-12-24)

- Built on the seam; exposes a single admin-gated audit feed for a workspace.
- `security/workspace_authorization.py`: added `list_audit(issuer, subject, workspace_id, limit=200)` — gated on `security.approvals.read`, scoped to the named workspace, returns its membership/lifecycle audit entries (`workspace.created`, member added/revoked) newest-first and bounded (limit 1–1000). It never discloses another workspace's trail.
- `mobile_api/workspace_rbac.py`: `GET /identity/workspaces/{workspace_id}/audit`, gated at the seam on `security.approvals.read` (owner, admin, security_admin; operator and viewer denied). Returns one feed with `membership_events` (workspace store) and `approval_requests` (approval ledger). A bad limit is `400`, a denial `403`, a store failure `503`.
- Tests: `tests/test_workspace_rbac.py` extended — admins receive member and approval events, operator and viewer are denied (`403`), and a non-integer or out-of-range limit is `400`.
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_workspace_rbac.py` + `test_workspace_authorization.py` = 38 passed, 0 failed; the router exposes 17 routes and `mobile_api.server` imports cleanly. The authoritative gate remains the full branch-head CI run.
- Scope/limitations: the feed surfaces membership events and approval requests; it does not yet include CRM or scanner mutations (those stores do not keep a per-workspace audit list), so a unified cross-store audit remains a later increment. No live-provider acceptance is claimed.
- Branch-head CI validation complete: CI run `51535697264` (attempt 1) passed all required jobs on head `1c4124f82265997528b192b79c3e14e1c7b420fa` — Windows Python tests, Flutter validation + Android build, and unsigned iOS Simulator validation. This increment is CI-validated. PR #92 remains open/draft, unmerged and undeployed.


## Local marketing service and protected campaign routes (2026-12-24)

- Built on the seam; adds a new local marketing service and protects it, closing the `marketing.*` permission gap.
- `agent/marketing_campaigns.py` (new): `MarketingCampaignStore` — encrypted, workspace-scoped, file-locked, atomic-write campaign store following the `sales_crm.py` conventions, with a mandatory deny-by-default `authorize_workspace` callback. Provider-neutral and offline: it performs no external email/marketing-provider calls, and a `sent` status records only an authorized local dispatch decision — actual delivery is a separate, unwired integration and is never implied or claimed. Campaigns have a draft/sent/cancelled lifecycle; create/update are draft-only; send (draft→sent) requires a subject and body.
- `mobile_api/workspace_rbac.py`: an `_marketing_store()` singleton wires the store with an authorize hook mapping actions to `marketing.read` (reads) / `marketing.write` (create/update) / `marketing.send` (send), deny-by-default. Five routes, each seam-gated: `GET .../marketing/campaigns` and `GET .../campaigns/{id}` (`marketing.read`); `POST .../marketing/campaigns` and `POST .../campaigns/{id}/content` (`marketing.write`); `POST .../campaigns/{id}/send` (`marketing.send`). Because `marketing.send` is held only by owner and admin, operators can draft and edit but cannot send — a deliberate privilege separation. Errors map `400`/`404`/`409`/`503`.
- Tests: `tests/test_marketing_campaigns.py` (new, added to CI) — store roundtrip, send requires subject+body and is terminal, authorization mandatory and denying, action→permission passthrough, unknown campaign/bad channel, and encrypted-at-rest (campaign content never appears in plaintext). `tests/test_workspace_rbac.py` — the read/write/send RBAC matrix, draft-only state (`409`), and validation mapping (`400`/`404`).
- Local verification (Python 3.13; 3.11 unavailable on this machine): `test_marketing_campaigns.py` + `test_workspace_rbac.py` + `test_workspace_authorization.py` = 47 passed, 0 failed; the router exposes 22 routes and `mobile_api.server` imports cleanly. The authoritative gate remains the full branch-head CI run.
- Scope/limitations: no external email/marketing-provider delivery is wired or claimed; `sent` is a local authorized-dispatch record only. A unified cross-store audit (including CRM/marketing mutations) and a workspace→request binding convention for non-path operations remain later increments.
- Branch-head CI validation for this increment is pending; PR #92 remains open/draft, unmerged and undeployed.

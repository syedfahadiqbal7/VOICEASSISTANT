# Authenticated ICE Restart and Renegotiation Protocol

**Status:** protocol specification; implementation and runtime acceptance are not yet complete.
**Applies to:** the authenticated mobile-offerer / desktop-answerer WebRTC session.

## Security invariants

- Every negotiation message remains inside the existing Ed25519-signed, session-bound signaling envelope. The relay continues to verify the paired mobile identity, desktop identity, session, sequence, expiry, and revocation; it does not interpret an unsigned negotiation payload as authorization.
- ICE restart does not renew a remote session, extend its ticket, change the paired device, or bypass session revocation. Both peers re-check active session authorization before accepting an offer, applying an answer, adding a candidate, and committing a generation.
- The DataChannel's X25519/Ed25519 handshake and AES-GCM sequence state are not reset or re-used by an ICE restart. Existing application frames remain discarded until the separate command authorization and human-approval gate is delivered.
- No candidate, answer, or delayed callback from an older generation may mutate the current peer state. Ambiguous state fails closed and closes the peer/signaling attachment.

## Negotiation identity

Each peer connection starts with **generation 1**. Each negotiation has:
- `generation`: positive safe integer, strictly increasing by exactly one for a newly initiated restart.
- `negotiation_id`: cryptographically random 128-bit lowercase hexadecimal identifier, unique within the remote session.
- `type` and bounded `sdp` for SDP offer/answer messages.

The signed signaling payloads are extended as follows:

- `sdp.offer`: exactly `{type: "offer", sdp, generation, negotiation_id}`.
- `sdp.answer`: exactly `{type: "answer", sdp, generation, negotiation_id}`.
- `ice.candidate`: exactly `{candidate, sdp_mid, sdp_m_line_index, generation, negotiation_id}`.

The initial offer uses generation 1. Candidates emitted for that offer carry generation 1 and its negotiation ID. Existing clients that omit these fields are not silently upgraded: protocol-version compatibility must be explicit, and the coordinated mobile/desktop release must deploy both peers together.

## State machine

1. **Stable(g):** both peers have committed generation `g`. Only the mobile offerer may initiate generation `g+1`.
2. **OfferPending(g+1, id):** mobile creates an ICE-restart offer, assigns a fresh ID, and sends the signed offer. It buffers local candidates tagged with this pair until the offer is queued.
3. **AnswerPending(g+1, id):** desktop accepts only an offer whose generation is exactly current+1 and whose ID has not been seen. It validates authorization and SDP size, applies the remote description, applies only buffered candidates for this exact pair, creates an answer, and returns a signed answer carrying the same generation and ID.
4. **Commit(g+1):** mobile accepts only the matching answer for its one pending negotiation, applies it, flushes only matching queued candidates, then commits the new generation. Desktop commits only after its answer has been successfully sent and the peer reports the expected negotiation state; implementation must define rollback/close behavior for failures.
5. **Stable(g+1):** stale offers, answers, and candidates from generations at or below the previous generation are rejected or discarded without mutating current state. Future-generation candidates are bounded and may be queued only when they match the single pending negotiation; otherwise reject.

Only one negotiation may be pending. Concurrent restart attempts, duplicate negotiation IDs, skipped generations, mismatched IDs, unsolicited answers, and candidates for unknown/future generations are rejected. A failed/timeout negotiation closes the peer rather than guessing whether either side committed.

## Candidate and resource limits

- Preserve the current 4 KiB candidate, 48 KiB SDP, 128-candidate queue, and signed-envelope limits.
- Keep separate bounded candidate queues for the active and single pending generation; never merge generations.
- Candidate parsing retains the current component/protocol/port/type and media-section validation.
- A negotiation deadline is required. Expiry cancels pending timers/queues and closes the peer or returns to a provably synchronized stable state; it must not leave one peer on a newer generation.
- ICE restart must use the existing server-issued, device-bound ICE configuration. TURN credentials are short-lived; refresh must fetch a new authenticated configuration before expiry and must not expose the TURN shared secret.

## Runtime compatibility and acceptance

Before enabling restart, verify the pinned `flutter_webrtc` and `aiortc` versions support the required ICE-restart SDP semantics. If either platform cannot produce/apply a standards-compliant restart offer, fail closed and retain bounded disconnect cleanup; do not simulate restart by reusing old SDP or silently creating an unrelated peer connection.

Required automated evidence:
- initial generation 1 negotiation and candidate exchange;
- successful generation 2 restart with a fresh ID;
- stale generation-1 candidate/answer rejection after generation 2 commits;
- wrong ID, skipped generation, duplicate offer, concurrent restart, and unsolicited answer rejection;
- candidate arrival before/after its matching offer/answer, with cross-generation isolation;
- revocation at every transition and authorization loss during restart;
- timeout, peer close, and cleanup while candidates or callbacks are queued;
- real in-process aiortc negotiation where the runtime supports ICE restart.

Required deployment evidence remains separate: mobile and desktop on independent networks, TURN forced, credential refresh, session expiry/revocation, and real-device acceptance. CI unit tests alone do not prove NAT traversal or live relay operation.


## Verified runtime compatibility (2026-12-15)

The pinned Flutter dependency (`flutter_webrtc ^1.7.0`) documents `RTCPeerConnection.restartIce()`; its 1.7.0 release notes are available at https://pub.dev/packages/flutter_webrtc/changelog. The pinned desktop dependency (`aiortc==1.17.2`) does not expose `restartIce()` or an ICE-restart option on `createOffer()`. In the tagged implementation, ICE gathering occurs only while the gatherer is new, and the transport start operation is one-shot. Sources: https://github.com/aiortc/aiortc/blob/1.17.2/src/aiortc/rtcpeerconnection.py and https://github.com/aiortc/aiortc/blob/1.17.2/src/aiortc/rtcicetransport.py.

**Implementation gate:** generation-bound signaling must not be enabled until the desktop runtime can demonstrably restart the existing ICE transport. Do not mutate private aiortc internals, reuse old SDP credentials, or replace the peer connection while representing that as an ICE restart. Evaluate a maintained runtime with explicit restart support or a reviewed upstream implementation, and require a real in-process two-peer restart regression before proceeding. The current bounded disconnect cleanup remains the safe behavior.

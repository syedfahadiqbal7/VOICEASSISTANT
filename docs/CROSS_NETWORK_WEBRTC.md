# Cross-network WebRTC setup

This document covers the WebRTC transport and device-authentication milestones
for the desktop and Flutter clients. The relay remains a signaling-only
forwarder. WebRTC carries diagnostic ping/pong plus a device-bound challenge
proof; it does not expose desktop commands, screen capture, audio, or video.

## Runtime

- Desktop: `aiortc` (Python 3.11+), hosted on a dedicated WebRTC worker thread.
- Mobile: `flutter_webrtc` for Android/iOS and supported desktop targets.
- Signaling: the existing authenticated WSS rendezvous relay and Ed25519-signed
  envelopes.
- SDP includes the gathered ICE candidates. The mobile client waits for ICE
  gathering to complete before returning its signed SDP answer.

## Short QR grant and active session

The QR authentication grant expires after the configured QR lifetime (the
desktop UI currently uses 120 seconds). Both peers must authenticate before
that deadline. The signed grant also carries a separate active-session expiry.
The default active session is four hours; the relay enforces an eight-hour
maximum. The session ends earlier if either peer disconnects, the user stops
the session, or the relay is restarted.

## STUN and TURN

Without ICE servers, direct host candidates may work on the same LAN, but
connections across NATs and cellular networks are not guaranteed. For reliable
cross-network connectivity, deploy a TURN service reachable by both devices.
STUN alone is not sufficient for symmetric NAT / CGNAT and restrictive
firewalls.

The desktop reads these optional environment variables:

- `VOICEASSISTANT_STUN_URLS`: comma-separated `stun:` / `stuns:` URLs.
- `VOICEASSISTANT_TURN_URLS`: comma-separated `turn:` / `turns:` URLs.
- `VOICEASSISTANT_TURN_SHARED_SECRET`: coturn REST-auth shared secret; at
  least 32 characters.

Example values (replace all hostnames and secrets):

```powershell
$env:VOICEASSISTANT_STUN_URLS = "stun:turn.example.com:3478"
$env:VOICEASSISTANT_TURN_URLS = "turn:turn.example.com:3478,turns:turn.example.com:5349"
$env:VOICEASSISTANT_TURN_SHARED_SECRET = "<generate-a-random-secret-of-at-least-32-characters>"
```

Configure coturn with the same shared secret and a public TLS certificate for
the `turns:` endpoint. The maintained self-hosted deployment package and operator
runbook are in [`deploy/coturn/`](../deploy/coturn/README.md). A minimal
configuration shape is:

```ini
listening-port=3478
tls-listening-port=5349
fingerprint
use-auth-secret
static-auth-secret=<same-random-secret-as-VOICEASSISTANT_TURN_SHARED_SECRET>
realm=turn.example.com
cert=/etc/letsencrypt/live/turn.example.com/fullchain.pem
pkey=/etc/letsencrypt/live/turn.example.com/privkey.pem
no-cli
no-multicast-peers
no-loopback-peers
min-port=49160
max-port=49200
```

Open UDP/TCP 3478, TCP 5349, and the configured UDP relay port range in
the TURN host firewall and upstream network firewall. Enable TLS certificates
and monitoring before production use. Restrict administrative access to the
TURN host; do not expose the coturn CLI.

The desktop generates per-device TURN REST credentials using HMAC-SHA1.
The shared secret is never sent to the phone. The username and credential are
included in a separate desktop-signed ICE configuration inside the QR payload,
not in SDP signaling frames. The mobile verifies that detached signature and
checks that the TURN username is bound to its enrolled device ID. The relay
authentication message contains only the relay grant and its signature, so
the relay service does not receive TURN credentials. Credential expiry is
aligned to the active session lifetime plus a five-minute grace period.

The QR is displayed only after explicit desktop authorization and is intended
for the selected already-paired phone. Protect it from unauthorized capture.
Never put static TURN usernames/passwords or the TURN shared secret in the
mobile source or repository.

## Current limitations

- The DataChannel accepts diagnostic `transport.ping` / `transport.pong`,
  the one-time remote authorization handshake, and bounded `remote.command`
  / `remote.response` frames for the documented command allowlist.
- The desktop issues the challenge through `RemoteSessionStore`, verifies the
  proof against the enrolled mobile Ed25519 key, and keeps the resulting
  short-lived access ticket only in desktop memory. The ticket is not sent to
  the phone, relay, or logs and is revoked when the WebRTC session closes.
- The desktop application explicitly enables the bounded local `/ws` bridge
  for its relay peer; `DesktopWebRtcSession` itself remains opt-in by default.
  Mobile's existing chat, schedules, undo, and approval command methods now
  route through this authenticated transport when a relay QR session is active.
  They continue to use the existing direct WebSocket path for legacy pairing.
- The command bridge does not add screen sharing, audio, or video.

- **Authorization ticket lifetime:** the desktop-issued command ticket
  defaults to four hours (the store enforces an eight-hour maximum). Its
  expiry is bounded by the enrolled-device authorization and is rechecked by
  the existing /ws API. Automatic ticket renewal is not implemented. When the
  ticket expires, the existing /ws authorization check rejects the connection
  and the remote session ends; the user must establish a new QR session.
- The implementation has not yet passed real cellular/CGNAT acceptance tests.
- Production deployment still requires a hardened TURN host, TLS validation,
  rate/abuse controls, monitoring, and security review.

## Command-channel authorization and routing

Any later remote-control DataChannel must be authorized through the existing
`RemoteSessionStore` ticket flow and the same device principal, RBAC, approval,
policy, and audit checks used by the existing mobile API. The four-hour relay
transport grant is not a command authorization ticket.

The planned bridge is:
1. **Implemented:** Desktop issues a short-lived `RemoteSessionStore` challenge
   over the authenticated DataChannel.
2. **Implemented:** Mobile signs the challenge with its enrolled Ed25519
   identity. Desktop verifies it and obtains a short-lived access ticket
   locally. The ticket stays on the desktop; the phone receives only an
   authorization-ready status.
3. **Implemented in the adapter milestone:** Desktop opens a loopback WebSocket
   client to the existing `/ws` endpoint with the existing session, ticket,
   and device headers. The ticket remains desktop-only.
4. **Implemented in the adapter milestone:** A bounded DataChannel adapter
   forwards only allowlisted JSON request and response frames. The existing
   server remains responsible for `_mobile_principal`, revalidation,
   `is_allowed`, rate limiting, approval routing, and `bridge` processing.

The adapter is enabled only by the desktop application's explicit constructor
flag and remains disabled for other callers by default. It always targets the
loopback `/ws` endpoint; do not dispatch raw DataChannel messages directly to
command handlers. Real-world acceptance and security testing are still required.

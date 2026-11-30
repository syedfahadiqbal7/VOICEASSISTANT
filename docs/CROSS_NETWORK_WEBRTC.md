# Cross-network WebRTC setup

This document covers the first WebRTC transport milestone for the desktop and
Flutter clients. The relay remains a signaling-only forwarder. WebRTC carries
only a diagnostic ping/pong DataChannel in this milestone; it does not expose
desktop commands, screen capture, audio, or video.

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
the `turns:` endpoint. A minimal configuration shape is:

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

- The diagnostic DataChannel accepts only `transport.ping` and
  `transport.pong`; all other messages are rejected.
- There is no remote-control command bridge, screen sharing, audio, or video.
- The implementation has not yet passed real cellular/CGNAT acceptance tests.
- Production deployment still requires a hardened TURN host, TLS validation,
  rate/abuse controls, monitoring, and security review.

## Future command-channel requirement

Any later remote-control DataChannel must be authorized through the existing
`RemoteSessionStore` ticket flow and the same device principal, RBAC, approval,
policy, and audit checks used by the existing mobile API. The four-hour relay
transport grant is not a command authorization ticket.

The planned bridge is:
1. Desktop issues a short-lived `RemoteSessionStore` challenge over the already
   authenticated DataChannel.
2. Mobile signs the challenge with its enrolled Ed25519 identity. Desktop
   verifies it and obtains a short-lived access ticket locally. The ticket
   stays on the desktop; the phone receives only an authorization-ready status.
3. Desktop opens a loopback WebSocket client to the existing `/ws` endpoint,
   supplying the existing `x-voiceassistant-session-id`,
   `x-voiceassistant-session-ticket`, and `x-voiceassistant-device-id`
   headers. The ticket is never sent through the relay or exposed to the phone.
4. A bounded DataChannel adapter forwards only the existing JSON request and
   response frames. The existing server remains responsible for
   `_mobile_principal`, revalidation, `is_allowed`, rate limiting, approval
   routing, and `bridge` processing. Tickets must be refreshed before expiry
   and must never be logged or persisted in plaintext.

This bridge is not implemented in this milestone. Do not dispatch raw
DataChannel messages directly to command handlers.

# Remote ICE / TURN configuration

VoiceAssistant's remote signaling broker transports authenticated SDP and ICE
signaling messages. A WebRTC peer connection also needs ICE server configuration
to discover a viable network path. This endpoint supplies STUN URLs and
short-lived coturn REST credentials to an already authenticated remote session.

## Endpoint

GET /remote/ice-servers

Required headers (from the active remote-session grant):
- x-voiceassistant-session-id
- x-voiceassistant-session-ticket
- x-voiceassistant-device-id

The request must use HTTPS. The server revalidates the device-bound ticket and
the enrolled device identity on every request, applies the per-device request
quota, and returns no shared secret.

## Environment

Example:

    VOICEASSISTANT_STUN_URLS=stun:stun.example.net:3478
    VOICEASSISTANT_TURN_URLS=turn:turn.example.net:3478?transport=udp,turns:turn.example.net:5349
    VOICEASSISTANT_TURN_SHARED_SECRET=replace-with-a-random-secret-of-at-least-32-bytes
    VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS=300

The TURN shared secret must match coturn's static-auth-secret and must be
provided through the deployment secret manager or protected environment file.
Do not commit it, put it in a QR code, or expose it to the Flutter application.
Use TLS for the API and prefer turns: for networks that block UDP.

The service generates coturn REST credentials using
username = expiry_unix_seconds:device_id and
credential = Base64(HMAC-SHA1(shared_secret, username)). The HMAC-SHA1
construction is coturn's time-limited REST authentication format; it is not
used for application message encryption. The default credential lifetime is
300 seconds and the accepted range is 60–1800 seconds.

Only stun: / stuns: URLs are accepted in the STUN list and only
turn: / turns: URLs in the TURN list. Embedded URL credentials,
fragments, unsupported query parameters, invalid ports and more than eight
URLs per list are rejected. The only supported query option is
transport=udp or transport=tcp.

## Response shape

Example fields: ice_servers contains STUN entries and TURN entries with
urls, username, credential, and credentialType=password. The response also
contains expires_at_ms and credential_ttl_seconds.

The response is session-authenticated and device-bound. Clients must refresh
credentials before expiry when establishing a new peer connection and must not
persist the TURN password in long-term secure storage.

## Current integration boundary

This change supplies and tests ICE configuration only. The current Flutter app
does not yet create a WebRTC peer connection, the desktop app does not yet host
an aiortc peer, and the existing signaling broker remains a signaling-only
path. TURN deployment, ICE gathering, authenticated DataChannel creation,
client-side E2E handshake, and separate-NAT acceptance tests remain required.
No cross-network remote-control capability should be considered available until
those client integrations and real-device tests pass.
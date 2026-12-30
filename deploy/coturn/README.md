# Self-hosted coturn deployment

This is an optional, independently operated TURN service for Voice Assistant
WebRTC. It does not host application commands, transcripts, prompts, files or
desktop APIs. TURN forwards encrypted WebRTC packets only.

The deployment targets a dedicated Linux host with a directly reachable public
IP (or a correctly configured upstream NAT). It uses host networking because
the UDP relay port range must be mapped consistently. Do not run this Compose
profile on a shared/untrusted host.

## 1. Prerequisites

- Dedicated supported Linux host with Docker Engine and Docker Compose v2.
- Public DNS name such as `turn.example.com`.
- A publicly trusted TLS certificate whose SAN includes that DNS name.
- Firewall/security-group control for the ports listed below.
- A trusted source from which to verify the coturn image and immutable digest.
- Time synchronization (NTP) on the TURN host and Voice Assistant desktop.

Do not use a floating image tag. Obtain and review the coturn release, provenance,
vulnerabilities and digest from your approved registry/source, then pin the
full `image@sha256:<64-hex>` reference in `.env`. The example intentionally
contains a non-deployable placeholder.

## 2. Prepare secrets and certificates

From this directory:

```bash
cp .env.example .env
# Edit .env and replace the image placeholder with a verified immutable digest.

mkdir -p secrets certs
cp turnserver.conf.example secrets/turnserver.conf
openssl rand -hex 32
```

Put the generated 64-character random value in `static-auth-secret=` in
`secrets/turnserver.conf`. Set `realm=` to the TURN DNS name. Copy the
certificate chain to `certs/fullchain.pem` and its matching private key to
`certs/privkey.pem`.

Protect the host files:

```bash
chmod 700 secrets certs
chmod 600 secrets/turnserver.conf certs/privkey.pem
chmod 644 certs/fullchain.pem
```

Ensure the coturn process in the pinned image can read the certificate and
private key; do not make the private key world-readable to work around a UID
mismatch. Use a host group/ACL matching the image's runtime UID if required.
The local Compose `file:` secret is a read-only file mount, not an encrypted
secret store. Protect the host, backups and deployment account accordingly.

If the TURN host is behind NAT, configure coturn's `external-ip=PUBLIC_IP/PRIVATE_IP`
directive in `secrets/turnserver.conf` and ensure the public/private mapping is
static. If the host has a directly assigned public IP, leave that directive
unset. Do not publish a guessed IP.

## 3. Firewall

Allow inbound to the TURN host only:

| Protocol | Port(s) | Purpose |
|---|---:|---|
| UDP and TCP | 3478 | TURN listener |
| TCP | 5349 | TURN over TLS |
| UDP | 49160–49200 | Relayed WebRTC media/data packets |

Apply the same restrictions in the cloud/network security group. The desktop
and phone initiate outbound connections; this does not require an inbound
desktop port or router port-forwarding. Do not advertise port 443 as a TURN
fallback unless a separate deployment and real client/network tests prove it.

The template blocks relay destinations in private, loopback, link-local,
CGNAT and multicast IPv4 ranges to reduce the risk of using TURN as an internal
network pivot. Keep those restrictions unless a reviewed deployment topology
requires a specific exception. Validate the `denied-peer-ip` directives with
the exact pinned coturn version before opening the service to clients.

## 4. Validate and start

Check that no placeholder remains and that the configuration and certificate
paths are correct. Then:

```bash
docker compose --env-file .env config --quiet
docker compose --env-file .env pull
docker compose --env-file .env up -d
docker compose ps
docker compose logs --tail=100 coturn
```

Review startup logs for configuration, certificate and listener errors. Verify
the TLS certificate from a separate machine:

```bash
openssl s_client -connect turn.example.com:5349 -servername turn.example.com -verify_return_error
```

A successful TLS handshake proves only the listener certificate; it does not
prove authenticated TURN allocation or WebRTC connectivity. Confirm that an
authenticated test client can allocate and relay traffic, and that the
application's selected ICE candidate pair is actually `relay`. Do not mark
the network acceptance gate complete based only on an open TCP port.

## 5. Configure the desktop

Set these variables only on the trusted desktop host/user environment, using
the organization's secret manager where available:

- `VOICEASSISTANT_TURN_URLS=turn:turn.example.com:3478,turns:turn.example.com:5349`
- `VOICEASSISTANT_TURN_SHARED_SECRET=<same secret as coturn>`

Optionally configure `VOICEASSISTANT_STUN_URLS` with approved STUN endpoints.
The desktop derives per-device, expiring TURN REST credentials. The shared
secret must never be placed in the mobile app, QR payload, relay signaling
service, source control or logs. Restart the desktop app after changing
environment configuration.

The current ICE URL parser accepts `turn:` / `turns:` URLs with host and
optional port. Keep the DNS name, certificate SAN and configured host aligned.

## 6. Operational controls

- Restrict SSH and Docker access to named administrators; host-network
  containers share the host network namespace.
- Keep Docker, kernel, coturn and certificates patched; rotate certificates
  before expiry.
- Monitor listener health, allocation count, bandwidth, CPU, memory, file
  descriptors and rejected allocations. Alert on unexpected allocation or
  bandwidth spikes.
- Retain only operational logs required for security and troubleshooting.
  Restrict access because client IPs and device-bound TURN usernames are
  network metadata. Never enable verbose logging in production without review.
- Set capacity quotas and bandwidth limits only after measuring expected
  concurrent sessions and relay bitrate; document the selected limits.
- Rotate the shared secret in a coordinated maintenance window: update the
  TURN server and desktop secret source together, restart/reload the service,
  then establish fresh sessions. Existing credentials will stop working.
- Keep TURN independent from the signaling relay and desktop API. Do not add
  routes from the TURN host to private application networks.

## 7. Cross-network acceptance matrix

Record the exact client OS/device, desktop network, phone network, ICE candidate
pair type, selected TURN transport, result and timestamp for every run. Never
record credentials or full SDP in the report.

- Desktop broadband ↔ phone cellular, then reverse roles.
- Home Wi-Fi behind CGNAT ↔ cellular.
- Double NAT ↔ cellular.
- UDP 3478 allowed and blocked.
- TURN/TCP 3478 and TURN/TLS 5349.
- TLS certificate mismatch/expiry (must fail closed).
- TURN process restart and network switch during an active session.
- Desktop sleep/resume, phone background/foreground and device revocation.
- Confirm no duplicate command is executed after reconnect and no command is
  replayed from the prior transport.

A test passes only when a real session is established through the intended
candidate pair, authorization/RBAC/approval checks remain enforced, and
disconnect/revocation tears down access. Keep the existing direct WebSocket
path available during rollout.

## 8. Stop and rollback

```bash
docker compose --env-file .env down
```

Then remove the desktop TURN URL configuration to return to direct LAN/VPN
transport. Do not delete the shared secret or certificates until incident,
audit and retention requirements are satisfied. This deployment does not
change the direct WebSocket service.

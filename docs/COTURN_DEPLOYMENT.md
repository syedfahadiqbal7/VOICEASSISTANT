# Self-hosted Coturn deployment

This optional TURN relay supports VoiceAssistant remote sessions. It does not
expose the desktop command API. Signaling, session-ticket validation, and
application-level end-to-end encryption remain separate requirements.

## Prerequisites

- A public server with a stable public IPv4 address and Docker Compose v2.
- A DNS name (for example turn.example.com) pointing to that address.
- A valid TLS certificate whose SAN includes that DNS name.
- Firewall/security-group access for the ports listed below.
- A cryptographically random shared secret of at least 32 bytes. Use the same
  value for VOICEASSISTANT_TURN_SHARED_SECRET in the API deployment and the
  Coturn deployment. Store it in your secret manager; do not commit it.

## Configure and start

1. Copy .env.turn.example to .env.turn on the relay host.
2. Set the public IP, TURN DNS realm, secret, and host directory containing
   fullchain.pem and privkey.pem.
3. Restrict .env.turn permissions (for example chmod 600 .env.turn).
4. Run docker compose --env-file .env.turn -f docker-compose.turn.yml config
   to validate interpolation, then run docker compose --env-file .env.turn
   -f docker-compose.turn.yml up -d.
5. Configure the API with the matching shared secret and TURN URLs, for example
   turn:turn.example.com:3478?transport=udp and
   turns:turn.example.com:5349?transport=tcp. Configure STUN separately.
6. Confirm the public firewall forwards the full relay range; opening only 3478
   is insufficient for media/data relay traffic.

## Required inbound firewall ports

| Port(s) | Protocol | Purpose |
| --- | --- | --- |
| 3478 | UDP and TCP | STUN/TURN |
| 5349 | TCP and UDP | TURN over TLS/DTLS |
| 49160-49200 | UDP and TCP | Allocated relay ports |

The relay range is intentionally bounded to simplify firewall policy. If it is
changed in Compose, update Coturn min-port / max-port arguments and firewall
rules together. Confirm provider support for UDP; TCP/TLS fallback does not
replace the preferred UDP path.

## Security and operations

- Use a unique random secret and rotate it in the API and Coturn together.
- Do not publish .env.turn, TLS private keys, or the shared secret in logs,
  support bundles, or source control.
- Keep the image version pinned and update it through reviewed dependency
  maintenance.
- Monitor allocation failures, bandwidth, CPU, memory, and abuse; apply host
  firewall and provider-level rate/volume controls.
- The sample does not deploy itself. Operators must provision DNS, certificates,
  firewall rules, host hardening, monitoring, and operational configuration.
- external-ip is set explicitly for public-address deployments. For a server
  behind NAT, confirm Coturn's public/private address mapping and test from
  outside that network before production use.

## Validation boundary

CI validates Compose YAML structure and security-sensitive configuration
invariants. It does not launch Coturn, validate a live certificate, open cloud
firewall rules, or prove NAT traversal. A real acceptance test requires two
devices on separate networks and a forced TURN relay candidate.

# Self-hosted Keycloak OIDC setup — identity verification foundation

This guide configures the VoiceAssistant API to trust a self-hosted Keycloak realm.
The code milestone currently provides strict RS256 JWT verification only; it does
not yet wire verified actors into workspace membership, RBAC, approval records,
or scanner admission.

## Keycloak prerequisites

1. Deploy Keycloak behind HTTPS with a stable DNS name and a valid certificate.
2. Create a dedicated realm for VoiceAssistant (example: `voiceassistant`).
3. Create an OIDC client for the VoiceAssistant API. Use a confidential client
   when a server-side authorization-code flow is later enabled; do not embed a
   client secret in the desktop/mobile application.
4. Configure the exact API audience as an audience mapper on access tokens.
   Example client ID/audience: `voiceassistant-api`.
5. Keep the realm's signing algorithm at RS256 until an independently reviewed
   algorithm migration is implemented.
6. Restrict realm administration, enable MFA for administrators, and configure
   appropriate session/token lifetimes.

## Runtime configuration

The next API integration step will load these values from protected environment
configuration (do not commit actual deployment values):

- `VOICEASSISTANT_OIDC_ISSUER`: exact realm issuer URL, e.g.
  `https://identity.example.com/realms/voiceassistant`.
- `VOICEASSISTANT_OIDC_AUDIENCE`: exact API audience, e.g.
  `voiceassistant-api`.
- `VOICEASSISTANT_OIDC_JWKS_URI`: same-origin realm cert endpoint, e.g.
  `https://identity.example.com/realms/voiceassistant/protocol/openid-connect/certs`.

The verifier refuses HTTP, cross-origin JWKS URLs, redirects, unknown algorithms,
wrong issuer/audience, expired/future tokens, weak RSA keys, and oversized metadata.
It uses the platform TLS trust store. Do not disable certificate validation.

## Identity and authorization boundary

- A verified OIDC `sub` is the stable external actor identifier, namespaced by
  the exact issuer. Treat the pair (`iss`, `sub`) as the actor key.
- Email is returned only when `email_verified` is exactly true.
- Do not use token-supplied `roles`, `groups`, `workspace_id`, or permission
  claims as authorization decisions. The application must resolve workspace
  membership and permissions from its own trusted store.
- Mobile device roles remain separate from human identity. An enrolled device's
  `admin/operator/approver/viewer` role is not a human account role.
- Missing identity configuration, invalid tokens, issuer/JWKS outages, and
  unresolved workspace membership must deny protected operations.

## Current gate

This is a verifier primitive with deterministic contract tests. A live Keycloak
realm, login/callback flow, refresh-token lifecycle, verified-actor session
store, workspace membership, admin UI, scanner admission, and production OIDC
acceptance test are not yet implemented. Do not expose protected API routes on
the strength of this module alone.

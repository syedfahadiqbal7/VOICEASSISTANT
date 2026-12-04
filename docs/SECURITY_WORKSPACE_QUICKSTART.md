# Security workspace quick start

This quick start covers the P1 mobile and Windows desktop user interfaces. It is a deployment guide, not a substitute for the on-prem acceptance checklist in `deploy/security-worker/README.md`.

## 1. Deploy identity and HTTPS

1. Pin the Keycloak and PostgreSQL images to verified immutable digests.
2. Copy `deploy/keycloak/.env.example` to a protected environment file outside the repository; generate unique database/bootstrap secrets.
3. Start Keycloak with `docker compose -f deploy/keycloak/compose.keycloak.yml up -d`.
4. Configure the Nginx example in `deploy/keycloak/nginx/keycloak.conf.example` with the actual internal DNS name and trusted certificate.
5. Verify `https://<host>/realms/voiceassistant/.well-known/openid-configuration` and the advertised JWKS endpoint.
6. Rotate the bootstrap administrator password, create named users, verify their email addresses and assign only the necessary realm roles.

Do not expose Keycloak's PostgreSQL port or loopback HTTP listener to the network.

## 2. Configure the API

Set the variables described in `deploy/keycloak/README.md`, including `VOICEASSISTANT_SECURITY_ENABLED=true`, the issuer/audience/client IDs, the explicit `VOICEASSISTANT_OIDC_ALLOWED_AZP` list, worker client ID, protected data/evidence paths and the independently protected `VOICEASSISTANT_DATA_KEY`. Restart the API and verify the Security routes are mounted. Keep the API and worker's encrypted stores on a storage backend whose lock and atomic-write semantics have been tested.

## 3. Configure clients

### Flutter

Build with `SECURITY_OIDC_ISSUER`, `SECURITY_OIDC_CLIENT_ID=voiceassistant-mobile` and `SECURITY_API_BASE_URL=https://<api-host>/security` dart-defines. Use the redirect URI `com.voiceassistant.mobile:/oauth2redirect`. Install only on devices that trust the internal CA. Do not set any HTTP or certificate-bypass option.

### Windows desktop

Set `VOICEASSISTANT_OIDC_ISSUER`, `VOICEASSISTANT_OIDC_DESKTOP_CLIENT_ID=voiceassistant-desktop` and `VOICEASSISTANT_SECURITY_API_URL=https://<api-host>/security`. If using a private CA, set `REQUESTS_CA_BUNDLE` to the CA bundle. Open **Security Workspace** from the desktop toolbar.

## 4. First-time access

1. Assign `platform_admin` only to a designated platform administrator.
2. Sign in on the desktop and create the workspace.
3. Add the operator and approver using **Add member (verified sign-in)**. Each person must complete their own Keycloak device authorization. Use a separate browser profile or sign out of an existing SSO session to avoid enrolling the wrong person. Workspace owners can subsequently change a member's role or remove a member; the owner cannot demote or remove themselves.
4. Sign in as the operator, request an authorization using an approved change reference and an absolute repository root.
5. Sign in as a different approver and approve or reject with a reason.
6. Return to the requester and activate the approved engagement.
7. Submit the allowed Semgrep, Gitleaks or Trivy scan. Review normalized findings and verify that evidence is encrypted and workspace-scoped.

## 5. Operational limits

- Only explicitly authorized repository roots are enabled in this P1 UI.
- Network scanning, DAST and production targets are not enabled.
- Real scans require digest-pinned local images, reviewed Semgrep/Gitleaks rules and an up-to-date offline Trivy database.
- Revoke the engagement during a test scan and verify queued/running cancellation behavior.
- CI success does not equal production readiness. Complete the full on-prem acceptance runbook and independent security review before production use.

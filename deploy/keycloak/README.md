# Self-hosted Keycloak for VoiceAssistant

This deployment is an on-prem identity-provider foundation. It intentionally binds Keycloak to loopback; publish it only through an independently managed reverse proxy with a valid TLS certificate, strict host allow-list, request-size limits and forwarded-header trust restricted to that proxy.

## Deploy

1. Copy this directory to the on-prem identity host.
2. Create a protected environment file outside source control. Set:
   - `KEYCLOAK_IMAGE`: official Keycloak image reference pinned to an immutable `@sha256:<64-hex>` digest.
   - `KEYCLOAK_DB_IMAGE`: PostgreSQL image pinned to an immutable digest.
   - `KEYCLOAK_PUBLIC_URL`: external HTTPS URL, for example `https://sso.example.internal`.
   - `KEYCLOAK_DB_PASSWORD`, `KEYCLOAK_BOOTSTRAP_ADMIN`, `KEYCLOAK_BOOTSTRAP_PASSWORD`.
3. Restrict the environment file to the deployment account (Linux mode 0600). Never commit real secrets.
4. Run `docker compose -f compose.keycloak.yml up -d`.
5. Configure the reverse proxy to forward HTTPS requests to `127.0.0.1:8080`, set `X-Forwarded-Proto` and `X-Forwarded-Host`, and ensure only that proxy can reach the listener.
6. Sign in with the bootstrap administrator, rotate its password, and create named human users. Keep self-registration disabled and require verified email.
7. Assign realm roles only after checking each person's employment/authorization. Use `platform_admin` only for platform operators; use workspace membership for normal access.
8. Assign realm role `scanner_worker` to the service-account user `service-account-voiceassistant-scanner-worker`. Do not grant this role to human users. Keep the scanner client secret only in the worker service's secret store.

The imported realm defines:
- `voiceassistant-api`: API audience/resource identifier.
- `voiceassistant-mobile`: public OIDC client using Authorization Code + PKCE S256; redirect URI `com.voiceassistant.mobile:/oauth2redirect`.
- `voiceassistant-desktop`: public OIDC client using Keycloak Device Authorization Grant; desktop access tokens remain memory-only. Enable the Device Authorization Grant flow for this client.
- `voiceassistant-scanner-worker`: confidential client with service accounts enabled.
- Least-privilege realm roles for platform administration, workspace ownership, approval, operation, viewing and scanner execution.

## VoiceAssistant API configuration

Set these values in the API process environment (not in source control):

- `VOICEASSISTANT_SECURITY_ENABLED=true`
- `VOICEASSISTANT_OIDC_ISSUER=https://<your-host>/realms/voiceassistant`
- `VOICEASSISTANT_OIDC_AUDIENCE=voiceassistant-api`
- `VOICEASSISTANT_OIDC_CLIENT_ID=voiceassistant-api`
- `VOICEASSISTANT_OIDC_ALLOWED_AZP=voiceassistant-mobile,voiceassistant-desktop` (only list explicitly registered interactive clients)
- `VOICEASSISTANT_OIDC_WORKER_CLIENT_ID=voiceassistant-scanner-worker`
- `VOICEASSISTANT_SECURITY_ENGAGEMENT_STORE=<protected-data-dir>/security-engagements.json`
- `VOICEASSISTANT_SECURITY_CONTROL_STORE=<protected-data-dir>/security-control-plane.json`
- `VOICEASSISTANT_SECURITY_DATA_DIR=<protected-data-dir>`
- `VOICEASSISTANT_SECURITY_EVIDENCE_DIR=<protected-data-dir>/evidence`
- `VOICEASSISTANT_DATA_KEY=<32-byte-hex-key>` from the protected OS secret store; never store it beside the encrypted files.

The API routes reject non-HTTPS requests. If TLS terminates at a reverse proxy, configure Uvicorn's trusted proxy IP list narrowly; never trust arbitrary forwarded headers.

The API exposes these OIDC-protected routes:
- `GET /security/me`, `GET /security/workspaces`, `GET /security/workspaces/{id}/members`, and `GET /security/workspaces/{id}/approvals` — verified identity and workspace-scoped read models. Approval records include the exact scope used by the requester to activate the approved engagement.
- `POST /security/workspaces` — platform administrator creates a workspace.
- `POST /security/workspaces/{id}/members` — owner adds a member using that member's separately verified OIDC access token (not a caller-supplied subject string).
- `POST /security/workspaces/{id}/members/{subject}/role` and `/remove` — owner-only role changes and member removal; the workspace owner cannot be demoted or removed.
- `POST /security/approvals`, `POST /security/approvals/{id}/approve`, `POST /security/approvals/{id}/reject` — two-person, scope-fingerprint-bound approvals.
- `POST /security/engagements` and `POST /security/workspaces/{workspace}/engagements/{id}/revoke`.
- `POST /security/scans` — admits only approved repository scans for Semgrep, Gitleaks or Trivy.
- `GET /security/workspaces/{id}/scans`, `GET /security/workspaces/{id}/scans/{job}` and `GET /security/workspaces/{id}/scans/{job}/evidence` — workspace-member-only job status and normalized findings.
- `GET /security/worker/jobs/queued`, `POST /security/worker/jobs/{id}/claim`, `POST /security/worker/jobs/{id}/complete` — service-account-only worker endpoints.

Enable the API by setting `VOICEASSISTANT_SECURITY_ENABLED=true` plus the OIDC and encrypted-store variables above, then restart the API. Without this explicit flag the Security routes are not mounted.

## Run the scanner daemon

On the dedicated Docker worker host, configure:
- The same `VOICEASSISTANT_OIDC_ISSUER`, `VOICEASSISTANT_OIDC_AUDIENCE`, `VOICEASSISTANT_OIDC_CLIENT_ID` and `VOICEASSISTANT_OIDC_WORKER_CLIENT_ID` values as the API.
- `VOICEASSISTANT_OIDC_WORKER_CLIENT_SECRET` from a protected secret store.
- `VOICEASSISTANT_SECURITY_DATA_DIR` pointing to the same encrypted engagement/control-store location, with the same data-protection key access as the API.
- `VOICEASSISTANT_SECURITY_EVIDENCE_DIR`, `VOICEASSISTANT_SEMGREP_IMAGE`, `VOICEASSISTANT_GITLEAKS_IMAGE`, `VOICEASSISTANT_TRIVY_IMAGE`, `VOICEASSISTANT_SCANNER_RULES_DIR` and `VOICEASSISTANT_TRIVY_CACHE_DIR`.

Preload the digest-pinned images before disconnecting the scanner host from outbound network access. Populate and review local rules and the Trivy database. Start the service with `python security_worker_cli.py`. The worker obtains short-lived Keycloak client-credentials tokens, verifies the dedicated service-account identity, polls only queued job IDs, rechecks authorization during execution and kills a running container when approval is revoked. The API accepts human access tokens only from the explicitly configured `VOICEASSISTANT_OIDC_ALLOWED_AZP` interactive clients; the default remains `voiceassistant-mobile`. Run it under a dedicated OS account with access only to the scanner source roots and its own evidence directory.

## Scanner worker configuration

The worker host needs Docker Engine with Linux containers and locally preloaded scanner images. Configure immutable digest references and local offline assets in the worker process:

- Semgrep image pinned by digest, plus a reviewed local `semgrep.yml`.
- Gitleaks image pinned by digest; optional reviewed `gitleaks.toml`.
- Trivy image pinned by digest, plus a pre-populated vulnerability database cache.
- An encrypted evidence directory with workspace-specific access controls.

The worker runs containers with `--network none`, `--pull=never`, a read-only root filesystem, read-only source/rules/database mounts, no capabilities, no-new-privileges, PID/memory/CPU bounds and a bounded execution time/output size. Scanner output is normalized; raw output is discarded because secret scanners may emit secret values.

## Operational security

- Back up Keycloak's PostgreSQL database and VoiceAssistant's encrypted security stores; test restoration.
- Protect the encryption key independently from the encrypted files.
- Monitor IdP availability, failed authentication, role changes, approval events and worker failures.
- Rotate bootstrap and service-account credentials; rotate signing keys under a documented overlap procedure.
- Do not expose the database or Docker socket to the API container.
- DAST/network scanning remains disabled until a dedicated egress proxy, DNS/IP pinning, redirect revalidation and target firewall policy are deployed and tested.
- This template does not create users, issue real authorization approvals, provision TLS certificates or deploy infrastructure automatically. Complete those operator-controlled steps before enabling the security API.


## Security workspace clients

### Mobile (Authorization Code + PKCE)

Build the Flutter application with the following compile-time values. The API URL must include the `/security` prefix and use a trusted HTTPS certificate:

```powershell
flutter build apk --release `
  --dart-define=SECURITY_OIDC_ISSUER=https://sso.example.internal/realms/voiceassistant `
  --dart-define=SECURITY_OIDC_CLIENT_ID=voiceassistant-mobile `
  --dart-define=SECURITY_API_BASE_URL=https://voiceassistant.example.internal/security
```

The iOS build uses the same values. The app uses the registered custom-scheme redirect URI, native system-browser authorization, PKCE, secure storage for access/refresh tokens, refresh-token rotation and local sign-out. Never use an HTTP API URL or disable certificate validation.

### Windows desktop (Device Authorization Grant)

Set these environment variables for the VoiceAssistant desktop process:

- `VOICEASSISTANT_OIDC_ISSUER=https://sso.example.internal/realms/voiceassistant`
- `VOICEASSISTANT_OIDC_DESKTOP_CLIENT_ID=voiceassistant-desktop`
- `VOICEASSISTANT_SECURITY_API_URL=https://voiceassistant.example.internal/security`
- Optionally set `REQUESTS_CA_BUNDLE` to the trusted internal CA PEM bundle.

Open **Security Workspace** in the desktop toolbar. The client opens Keycloak's verification page and displays the one-time user code. For adding a workspace member, the owner starts a separate device authorization so the new member authenticates as themselves; if the browser has an existing Keycloak session, sign out first or use a separate browser profile. The desktop access token is held in memory only and discarded on sign-out or window close. No password or client secret is embedded in the desktop app.

### Workspace and approval lifecycle

1. A platform administrator creates a workspace and assigns distinct verified human identities as operators and approvers.
2. An operator submits an authorization request containing the engagement, change reference, start/expiry, repository roots, scan types and justification.
3. A different workspace approver approves or rejects the exact immutable scope. Self-approval is denied server-side.
4. The requester activates the approved engagement. The approval response carries the exact scope fingerprinted at request time; any altered scope is rejected.
5. An operator submits Semgrep, Gitleaks or Trivy against a repository root within the approved scope. The worker revalidates authorization before claim and during execution.
6. Workspace members view job status and normalized findings; an approver can revoke the engagement. Queued jobs are blocked and running jobs receive cancellation.

The UI currently exposes repository-only scanner operations. Web/API DAST remains disabled until the separate network egress safety controls are deployed.


The TLS reverse-proxy example is at `deploy/keycloak/nginx/keycloak.conf.example`. Replace its hostname and certificate paths, validate the configuration, and ensure the Keycloak loopback listener is reachable only from that proxy. The `.env.example` is a placeholder only; replace image references with verified immutable digests and generate all secrets independently. Scanner host deployment and real-environment acceptance are documented in `deploy/security-worker/README.md`.

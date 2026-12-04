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
- `voiceassistant-mobile`: public OIDC client using Authorization Code + PKCE S256.
- `voiceassistant-scanner-worker`: confidential client with service accounts enabled.
- Least-privilege realm roles for platform administration, workspace ownership, approval, operation, viewing and scanner execution.

## VoiceAssistant API configuration

Set these values in the API process environment (not in source control):

- `VOICEASSISTANT_SECURITY_ENABLED=true`
- `VOICEASSISTANT_OIDC_ISSUER=https://<your-host>/realms/voiceassistant`
- `VOICEASSISTANT_OIDC_AUDIENCE=voiceassistant-api`
- `VOICEASSISTANT_OIDC_CLIENT_ID=voiceassistant-api`
- `VOICEASSISTANT_OIDC_WORKER_CLIENT_ID=voiceassistant-scanner-worker`
- `VOICEASSISTANT_SECURITY_ENGAGEMENT_STORE=<protected-data-dir>/security-engagements.json`
- `VOICEASSISTANT_SECURITY_CONTROL_STORE=<protected-data-dir>/security-control-plane.json`

The API routes reject non-HTTPS requests. If TLS terminates at a reverse proxy, configure Uvicorn's trusted proxy IP list narrowly; never trust arbitrary forwarded headers.

The API exposes these OIDC-protected routes:
- `POST /security/workspaces` — platform administrator creates a workspace.
- `POST /security/workspaces/{id}/members` — owner adds a member by presenting that member's own verified OIDC access token (not a caller-supplied subject string).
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

Preload the digest-pinned images before disconnecting the scanner host from outbound network access. Populate and review local rules and the Trivy database. Start the service with `python security_worker_cli.py`. The worker obtains short-lived Keycloak client-credentials tokens, verifies the dedicated service-account identity, polls only queued job IDs, rechecks authorization during execution and kills a running container when approval is revoked. The API accepts human access tokens only from the `voiceassistant-mobile` authorized party by default; change the verifier configuration deliberately if another interactive OIDC client is introduced. Run it under a dedicated OS account with access only to the scanner source roots and its own evidence directory.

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

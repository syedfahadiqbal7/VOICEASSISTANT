# On-prem Security scanner worker deployment and acceptance

The scanner daemon is a separate host/service from the VoiceAssistant desktop and API. Do not mount the Docker socket into the API process. Run the worker under a dedicated OS identity with access only to approved repository roots, the encrypted control/engagement store, the evidence directory and the Docker daemon.

## Required configuration

Set these in the worker's protected service environment (never commit secrets):

- `VOICEASSISTANT_OIDC_ISSUER`, `VOICEASSISTANT_OIDC_AUDIENCE`, `VOICEASSISTANT_OIDC_CLIENT_ID`, `VOICEASSISTANT_OIDC_WORKER_CLIENT_ID`
- `VOICEASSISTANT_OIDC_WORKER_CLIENT_SECRET` from the OS secret store
- `VOICEASSISTANT_SECURITY_DATA_DIR` and `VOICEASSISTANT_SECURITY_EVIDENCE_DIR`
- `VOICEASSISTANT_SEMGREP_IMAGE`, `VOICEASSISTANT_GITLEAKS_IMAGE`, `VOICEASSISTANT_TRIVY_IMAGE`
- `VOICEASSISTANT_SCANNER_RULES_DIR` containing reviewed `semgrep.yml` and optional `gitleaks.toml`
- `VOICEASSISTANT_TRIVY_CACHE_DIR` containing the approved, current offline vulnerability database

API and worker must use the same encryption key and a storage backend with reliable cross-process locking and atomic replacement semantics. If the deployment uses multiple hosts, validate the selected shared storage's locking guarantees under concurrent load before enabling job admission. Do not assume that arbitrary NFS/SMB mounts provide safe locking.

## Image and data provisioning

1. Select scanner versions approved by the security owner.
2. Pull each scanner image from the trusted registry, inspect signatures/provenance according to organizational policy, resolve the immutable manifest digest, and configure the full `repository:tag@sha256:<digest>` reference.
3. Preload images on the isolated worker host. Worker execution uses `--pull=never`; it must not download code or images at scan time.
4. Stage Semgrep rules from the reviewed internal rules repository.
5. Populate the Trivy DB and Java DB in a controlled update process, verify freshness and provenance, then mount the database read-only.
6. Keep the worker's outbound network disabled except for the explicitly approved Keycloak token endpoint and API control-plane endpoint. Scanner containers themselves run with `--network none`.

## Acceptance test (must run against the real on-prem environment)

- [ ] Verify API HTTPS certificate chain, hostname, TLS version and trusted proxy forwarding.
- [ ] Verify Keycloak discovery issuer and JWKS endpoints are HTTPS and match the configured issuer.
- [ ] Test login with a verified human; unverified email, expired token, wrong audience, wrong issuer and unregistered `azp` must fail.
- [ ] Confirm workspace owner/operator/approver/viewer separation and cross-workspace isolation.
- [ ] Confirm requester cannot approve their own request; changed scope fingerprint and expired authorization are denied.
- [ ] Submit one authorized, non-production test repository for each of Semgrep, Gitleaks and Trivy.
- [ ] Verify the containers have no network, read-only source/rules/database mounts, no capabilities, no-new-privileges, resource limits and no host Docker socket mount.
- [ ] Seed a harmless synthetic test secret and verify Gitleaks reports only redacted metadata; no secret value appears in logs, API responses or evidence.
- [ ] Revoke an engagement while a scan is queued and while a scan is running; queued work must be blocked and running work stopped.
- [ ] Verify encrypted evidence is visible only to members of the owning workspace and that unauthorized users receive 403/404.
- [ ] Restore encrypted state and evidence from backup in a non-production recovery exercise.

A CI pass does not satisfy these environment acceptance checks. Do not enable production targets or network/DAST scanning as part of this P1 deployment.

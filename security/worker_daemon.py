"""Keycloak client-credentials token provider and polling scanner daemon."""
from __future__ import annotations

import os
import time
from urllib.parse import urlparse

import requests

from security.control_plane import SecurityControlPlane
from security.engagement_store import SecurityEngagementStore
from security.evidence_store import EvidenceStore
from security.oidc_identity import KeycloakOIDCVerifier, OIDCSettings
from security.scanner_worker import DockerScannerWorker
from security.worker_service import SecurityScanWorkerService


class KeycloakWorkerTokenProvider:
    def __init__(self, issuer: str, client_id: str, client_secret: str, *, http=requests):
        if not issuer.startswith("https://") and urlparse(issuer).hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError("Keycloak issuer must use HTTPS")
        if not client_id or not client_secret:
            raise ValueError("Scanner service-account credentials are required")
        self.issuer, self.client_id, self.client_secret = issuer.rstrip("/"), client_id, client_secret
        self.http = http
        self._token = ""
        self._refresh_at = 0.0
        self._token_endpoint = ""

    def get_token(self) -> str:
        now = time.monotonic()
        if self._token and now < self._refresh_at:
            return self._token
        if not self._token_endpoint:
            try:
                response = self.http.get(
                    self.issuer + "/.well-known/openid-configuration", timeout=5
                )
                response.raise_for_status()
                metadata = response.json()
            except Exception as error:
                raise RuntimeError("Keycloak discovery failed for scanner worker") from error
            endpoint = metadata.get("token_endpoint") if isinstance(metadata, dict) else None
            parsed = urlparse(endpoint or "")
            if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1"}:
                raise RuntimeError("Keycloak token endpoint must use HTTPS")
            if not parsed.netloc:
                raise RuntimeError("Keycloak token endpoint is invalid")
            self._token_endpoint = endpoint
        try:
            response = self.http.post(
                self._token_endpoint, timeout=5,
                data={"grant_type": "client_credentials", "client_id": self.client_id,
                      "client_secret": self.client_secret},
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as error:
            self._token = ""
            raise RuntimeError("Keycloak scanner service authentication failed") from error
        token, lifetime = payload.get("access_token"), payload.get("expires_in")
        if not isinstance(token, str) or not token or type(lifetime) is not int or lifetime < 60:
            raise RuntimeError("Keycloak returned an invalid scanner service token")
        self._token = token
        self._refresh_at = time.monotonic() + max(10, lifetime - 45)
        return self._token


def build_worker_from_environment() -> tuple[SecurityScanWorkerService, KeycloakOIDCVerifier, KeycloakWorkerTokenProvider]:
    issuer = os.environ["VOICEASSISTANT_OIDC_ISSUER"]
    audience = os.environ.get("VOICEASSISTANT_OIDC_AUDIENCE", "voiceassistant-api")
    api_client = os.environ.get("VOICEASSISTANT_OIDC_CLIENT_ID", "voiceassistant-api")
    worker_client = os.environ.get("VOICEASSISTANT_OIDC_WORKER_CLIENT_ID", "voiceassistant-scanner-worker")
    settings = OIDCSettings(issuer, audience, api_client)
    verifier = KeycloakOIDCVerifier(settings)
    token_provider = KeycloakWorkerTokenProvider(
        issuer, worker_client, os.environ["VOICEASSISTANT_OIDC_WORKER_CLIENT_SECRET"]
    )
    data_dir = os.environ["VOICEASSISTANT_SECURITY_DATA_DIR"]
    engagement_store = SecurityEngagementStore(os.getenv(
        "VOICEASSISTANT_SECURITY_ENGAGEMENT_STORE", os.path.join(data_dir, "engagements.json")
    ))
    control = SecurityControlPlane(os.getenv(
        "VOICEASSISTANT_SECURITY_CONTROL_STORE", os.path.join(data_dir, "control-plane.json")
    ), engagement_store)
    images = {
        "semgrep": os.environ["VOICEASSISTANT_SEMGREP_IMAGE"],
        "gitleaks": os.environ["VOICEASSISTANT_GITLEAKS_IMAGE"],
        "trivy": os.environ["VOICEASSISTANT_TRIVY_IMAGE"],
    }
    scanner = DockerScannerWorker(
        images, rules_dir=os.environ["VOICEASSISTANT_SCANNER_RULES_DIR"],
        trivy_cache_dir=os.environ["VOICEASSISTANT_TRIVY_CACHE_DIR"],
        timeout_seconds=int(os.getenv("VOICEASSISTANT_SCANNER_TIMEOUT_SECONDS", "900")),
    )
    evidence = EvidenceStore(os.getenv(
        "VOICEASSISTANT_SECURITY_EVIDENCE_DIR", os.path.join(data_dir, "evidence")
    ))
    return SecurityScanWorkerService(control, scanner, evidence), verifier, token_provider


def run_worker_forever(poll_seconds: float = 5.0) -> None:
    service, verifier, token_provider = build_worker_from_environment()
    worker_client = os.environ.get("VOICEASSISTANT_OIDC_WORKER_CLIENT_ID", "voiceassistant-scanner-worker")
    while True:
        try:
            worker = verifier.verify_worker(token_provider.get_token(), worker_client)
            results = service.execute_next(worker, limit=10)
            if not results:
                time.sleep(max(1.0, min(float(poll_seconds), 60.0)))
        except KeyboardInterrupt:
            return
        except Exception:
            # Never log bearer tokens, client secrets, scanner stdout or raw evidence.
            import logging
            logging.getLogger("voiceassistant.security_worker").exception(
                "Security scan worker cycle failed",
                extra={"event": "security.worker_cycle_failed"},
            )
            time.sleep(max(2.0, min(float(poll_seconds), 60.0)))

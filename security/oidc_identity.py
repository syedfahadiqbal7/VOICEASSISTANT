"""Keycloak/OIDC verification for human users and dedicated scanner workers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import jwt
import requests


class IdentityError(ValueError):
    """Authentication or identity-claim validation failed."""


@dataclass(frozen=True)
class OIDCSettings:
    issuer: str
    audience: str
    client_id: str
    timeout_seconds: float = 5.0
    allowed_authorized_parties: tuple[str, ...] = ("voiceassistant-mobile",)

    def __post_init__(self) -> None:
        parsed = urlparse(self.issuer)
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("OIDC issuer must use HTTPS")
        if not parsed.netloc or not self.audience or not self.client_id:
            raise ValueError("OIDC issuer, audience and client_id are required")


@dataclass(frozen=True)
class HumanPrincipal:
    subject: str
    issuer: str
    email: str
    display_name: str
    roles: frozenset[str]
    claims: dict[str, Any]


@dataclass(frozen=True)
class WorkerPrincipal:
    subject: str
    issuer: str
    client_id: str
    roles: frozenset[str]


class KeycloakOIDCVerifier:
    """Validate signed RS256 tokens against Keycloak discovery and cached JWKS."""

    _KNOWN_ROLES = {
        "platform_admin", "security_workspace_owner", "security_approver",
        "security_operator", "security_viewer", "scanner_worker",
    }

    def __init__(self, settings: OIDCSettings, *, http=requests, jwks_client_factory=None):
        self.settings = settings
        self._http = http
        self._jwks_client_factory = jwks_client_factory or jwt.PyJWKClient
        self._metadata: dict[str, Any] | None = None
        self._jwks_client = None

    def _load_metadata(self) -> dict[str, Any]:
        if self._metadata is not None:
            return self._metadata
        url = self.settings.issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            response = self._http.get(url, timeout=self.settings.timeout_seconds)
            response.raise_for_status()
            metadata = response.json()
        except Exception as error:
            raise IdentityError("OIDC discovery is unavailable") from error
        if not isinstance(metadata, dict) or metadata.get("issuer") != self.settings.issuer:
            raise IdentityError("OIDC discovery issuer mismatch")
        jwks_uri = metadata.get("jwks_uri")
        parsed = urlparse(jwks_uri or "")
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise IdentityError("OIDC JWKS endpoint must use HTTPS")
        if not parsed.netloc:
            raise IdentityError("OIDC JWKS endpoint is invalid")
        self._metadata = metadata
        self._jwks_client = self._jwks_client_factory(
            jwks_uri, cache_keys=True, timeout=self.settings.timeout_seconds
        )
        return metadata

    def _decode(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or not token or len(token) > 32768:
            raise IdentityError("Bearer token is missing or invalid")
        metadata = self._load_metadata()
        try:
            key = self._jwks_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, key.key, algorithms=["RS256"], audience=self.settings.audience,
                issuer=self.settings.issuer,
                options={"require": ["exp", "iat", "iss", "sub", "aud"]}, leeway=30,
            )
        except Exception as error:
            raise IdentityError("OIDC bearer token validation failed") from error
        if not isinstance(claims, dict) or claims.get("iss") != metadata["issuer"]:
            raise IdentityError("OIDC issuer or claims are invalid")
        if not isinstance(claims.get("sub"), str) or not claims["sub"].strip() or len(claims["sub"]) > 256:
            raise IdentityError("OIDC subject is invalid")
        return claims

    def _roles(self, claims: dict[str, Any], client_id: str) -> frozenset[str]:
        realm = claims.get("realm_access") or {}
        resources = claims.get("resource_access") or {}
        client = resources.get(client_id, {}) if isinstance(resources, dict) else {}
        realm_roles = realm.get("roles", []) if isinstance(realm, dict) else None
        client_roles = client.get("roles", []) if isinstance(client, dict) else None
        if not isinstance(realm_roles, list) or not isinstance(client_roles, list):
            raise IdentityError("OIDC role claims are malformed")
        return frozenset(role for role in realm_roles + client_roles
                         if isinstance(role, str) and role in self._KNOWN_ROLES)

    def verify(self, bearer_token: str) -> HumanPrincipal:
        claims = self._decode(bearer_token)
        if claims.get("azp") not in self.settings.allowed_authorized_parties:
            raise IdentityError("OIDC authorized party is not an approved human client")
        email = claims.get("email")
        if not isinstance(email, str) or not email.strip() or claims.get("email_verified") is not True:
            raise IdentityError("A verified human email identity is required")
        name = claims.get("name") or claims.get("preferred_username") or email
        if not isinstance(name, str):
            name = email
        return HumanPrincipal(
            subject=claims["sub"], issuer=self.settings.issuer, email=email.strip().lower(),
            display_name=name[:256], roles=self._roles(claims, self.settings.client_id),
            claims=dict(claims),
        )

    def verify_worker(self, bearer_token: str, service_client_id: str) -> WorkerPrincipal:
        """Accept only a dedicated Keycloak service-account token with worker role."""
        if not isinstance(service_client_id, str) or not service_client_id or len(service_client_id) > 128:
            raise IdentityError("Worker service client ID is invalid")
        claims = self._decode(bearer_token)
        expected_username = "service-account-" + service_client_id
        if claims.get("azp") != service_client_id or claims.get("preferred_username") != expected_username:
            raise IdentityError("Token is not from the configured scanner service account")
        roles = self._roles(claims, service_client_id)
        if "scanner_worker" not in roles:
            raise IdentityError("scanner_worker service role is required")
        return WorkerPrincipal(claims["sub"], self.settings.issuer, service_client_id, roles)

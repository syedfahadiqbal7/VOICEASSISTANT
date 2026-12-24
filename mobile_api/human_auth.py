"""Bearer-token authentication for verified human OIDC identities.

This boundary is deliberately separate from paired mobile-device authentication.
It establishes identity only; workspace membership and permissions are resolved by
a later authorization service and are never inferred from token role claims.
"""
from __future__ import annotations

import os
from functools import lru_cache

from fastapi import HTTPException, Request

from security.oidc import (
    OIDCConfiguration,
    OIDCVerificationError,
    OIDCTokenVerifier,
    VerifiedActor,
)


@lru_cache(maxsize=8)
def _verifier_for(issuer: str, audience: str, jwks_uri: str) -> OIDCTokenVerifier:
    configuration = OIDCConfiguration(
        issuer=issuer,
        audience=audience,
        jwks_uri=jwks_uri,
    )
    return OIDCTokenVerifier(configuration)


def _configured_verifier() -> OIDCTokenVerifier:
    issuer = os.environ.get("VOICEASSISTANT_OIDC_ISSUER", "").strip()
    audience = os.environ.get("VOICEASSISTANT_OIDC_AUDIENCE", "").strip()
    jwks_uri = os.environ.get("VOICEASSISTANT_OIDC_JWKS_URI", "").strip()
    if not issuer or not audience or not jwks_uri:
        raise HTTPException(
            status_code=503,
            detail="Human identity authentication is not configured",
        )
    try:
        return _verifier_for(issuer, audience, jwks_uri)
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=503,
            detail="Human identity authentication configuration is invalid",
        ) from error


def _bearer_token(authorization: str | None) -> str:
    if not isinstance(authorization, str):
        raise HTTPException(status_code=401, detail="Bearer authentication is required",
                            headers={"WWW-Authenticate": "Bearer"})
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or len(parts[1]) > 16 * 1024:
        raise HTTPException(status_code=401, detail="Bearer authentication is invalid",
                            headers={"WWW-Authenticate": "Bearer"})
    return parts[1]


def authenticate_human_request(request: Request) -> VerifiedActor:
    """Resolve a request's verified human actor or fail closed."""
    token = _bearer_token(request.headers.get("authorization"))
    verifier = _configured_verifier()
    try:
        return verifier.verify(token)
    except OIDCVerificationError as error:
        # Never return or log the submitted token or low-level verification detail.
        raise HTTPException(
            status_code=401,
            detail="Bearer token is invalid or expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error


def actor_response(actor: VerifiedActor) -> dict[str, str | None]:
    return {
        "issuer": actor.issuer,
        "subject": actor.subject,
        "email": actor.email,
        "display_name": actor.display_name,
    }

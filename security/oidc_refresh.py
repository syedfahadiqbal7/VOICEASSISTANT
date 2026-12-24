"""Compose provider refresh-token rotation with encrypted session renewal.

This fail-closed service renews a browser session by exchanging its stored provider
refresh token, atomically rotating the encrypted session's refresh token, and sliding
its expiry within the fixed absolute session lifetime. Detected refresh-token reuse,
or a provider that refuses the refresh token, revokes the local session and signals
that the human must authenticate again. The verified actor identity is taken from the
existing session and is never re-minted from a refreshed token.
"""
from __future__ import annotations

from security.oidc_sessions import (
    OIDCSession,
    OIDCSessionReuseError,
    OIDCSessionStore,
)
from security.oidc_token_exchange import (
    OIDCTokenEndpointConfiguration,
    OIDCTokenExchangeError,
    refresh_access_token,
    revoke_refresh_token,
)

_DEFAULT_EXTEND_SECONDS = 8 * 60 * 60


class OIDCRefreshError(RuntimeError):
    """OIDC session refresh or revocation could not be completed."""


class OIDCReauthenticationRequired(OIDCRefreshError):
    """The session can no longer be refreshed; the human must log in again."""


def refresh_browser_session(
    session_store: OIDCSessionStore,
    token_config: OIDCTokenEndpointConfiguration,
    *,
    session_id: str,
    extend_seconds: int = _DEFAULT_EXTEND_SECONDS,
    opener=None,
) -> OIDCSession:
    """Renew one browser session via provider refresh and atomic token rotation.

    Raises OIDCReauthenticationRequired when the session is gone, has no refresh
    token, the provider refuses the refresh, or refresh-token reuse is detected.
    Storage/transport problems propagate as their own exceptions for the caller to
    map to a retriable response.
    """
    session = session_store.get_session(session_id)
    if session is None:
        raise OIDCReauthenticationRequired("No active OIDC session to refresh")
    if not session.refresh_token:
        raise OIDCReauthenticationRequired("OIDC session has no refresh token to renew")
    try:
        response = refresh_access_token(
            token_config, refresh_token=session.refresh_token, opener=opener
        )
    except OIDCTokenExchangeError as error:
        # The provider refused the refresh token (expired, rotated away, or revoked).
        # Fail closed: revoke the local session and require re-authentication.
        session_store.revoke_session(session_id)
        raise OIDCReauthenticationRequired("Provider refused the OIDC refresh token") from error
    # Non-rotating providers omit a new refresh token; retain the current one.
    new_refresh = response.refresh_token or session.refresh_token
    try:
        rotated = session_store.rotate_refresh_token(
            session_id,
            expected_refresh_token=session.refresh_token,
            new_refresh_token=new_refresh,
            extend_seconds=extend_seconds,
        )
    except OIDCSessionReuseError as error:
        raise OIDCReauthenticationRequired("OIDC refresh token reuse detected") from error
    if rotated is None:
        raise OIDCReauthenticationRequired("OIDC session expired during refresh")
    return rotated


def revoke_browser_session(
    session_store: OIDCSessionStore,
    token_config: OIDCTokenEndpointConfiguration,
    *,
    session_id: str,
    opener=None,
) -> bool:
    """Revoke a session, including provider-side refresh-token revocation when configured.

    When a revocation endpoint is configured and the session holds a refresh token, the
    provider revocation must succeed before the local session is deleted, so a failed
    logout can be retried instead of silently degrading to a local-only deletion. A
    provider revocation failure propagates as OIDCTokenExchangeError. Returns whether a
    local session record was removed.
    """
    session = session_store.get_session(session_id)
    if (session is not None and session.refresh_token
            and token_config.revocation_endpoint is not None):
        revoke_refresh_token(token_config, refresh_token=session.refresh_token, opener=opener)
    return session_store.revoke_session(session_id)

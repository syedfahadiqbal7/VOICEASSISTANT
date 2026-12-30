"""Browser-based OIDC authorization-code routes.

The browser receives only an opaque Secure/HttpOnly session cookie. OAuth tokens
remain server-side; session records are encrypted by OIDCSessionStore.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from agent.data_protection import DataProtectionError
from mobile_api.human_auth import actor_response, _verifier_for
from security.oidc import OIDCConfiguration, OIDCVerificationError
from security.oidc_login import (
    OIDCLoginConfiguration,
    OIDCLoginError,
    OIDCLoginTransactionStore,
)
from security.oidc_refresh import (
    OIDCReauthenticationRequired,
    refresh_browser_session,
    revoke_browser_session,
)
from security.oidc_sessions import OIDCSessionError, OIDCSessionStore
from security.oidc_token_exchange import (
    OIDCTokenEndpointConfiguration,
    OIDCTokenExchangeError,
    OIDCTokenResponse,
    exchange_authorization_code,
)

_SESSION_LIFETIME_SECONDS = 8 * 60 * 60
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
transactions = OIDCLoginTransactionStore()


@dataclass(frozen=True)
class OIDCBrowserSettings:
    login: OIDCLoginConfiguration
    token_endpoint: OIDCTokenEndpointConfiguration
    jwks_uri: str
    session_cookie_name: str = "va_oidc_session"
    flow_cookie_name: str = "va_oidc_flow"


def _settings() -> OIDCBrowserSettings:
    issuer = os.environ.get("VOICEASSISTANT_OIDC_ISSUER", "").strip()
    client_id = os.environ.get("VOICEASSISTANT_OIDC_CLIENT_ID", "").strip()
    authorization_endpoint = os.environ.get("VOICEASSISTANT_OIDC_AUTHORIZATION_ENDPOINT", "").strip()
    token_endpoint = os.environ.get("VOICEASSISTANT_OIDC_TOKEN_ENDPOINT", "").strip()
    redirect_uri = os.environ.get("VOICEASSISTANT_OIDC_REDIRECT_URI", "").strip()
    jwks_uri = os.environ.get("VOICEASSISTANT_OIDC_JWKS_URI", "").strip()
    client_secret = os.environ.get("VOICEASSISTANT_OIDC_CLIENT_SECRET")
    revocation_endpoint = os.environ.get("VOICEASSISTANT_OIDC_REVOCATION_ENDPOINT", "").strip()
    if not all((issuer, client_id, authorization_endpoint, token_endpoint, redirect_uri, jwks_uri)):
        raise ValueError("OIDC browser login is not fully configured")
    session_cookie = os.environ.get("VOICEASSISTANT_OIDC_SESSION_COOKIE", "va_oidc_session").strip()
    flow_cookie = os.environ.get("VOICEASSISTANT_OIDC_FLOW_COOKIE", "va_oidc_flow").strip()
    if (not _COOKIE_NAME_RE.fullmatch(session_cookie)
            or not _COOKIE_NAME_RE.fullmatch(flow_cookie)
            or session_cookie == flow_cookie):
        raise ValueError("OIDC browser cookie names are invalid")
    login = OIDCLoginConfiguration(
        issuer=issuer,
        authorization_endpoint=authorization_endpoint,
        client_id=client_id,
        redirect_uri=redirect_uri,
    )
    token = OIDCTokenEndpointConfiguration(
        issuer=issuer,
        token_endpoint=token_endpoint,
        client_id=client_id,
        redirect_uri=redirect_uri,
        client_secret=client_secret or None,
        revocation_endpoint=revocation_endpoint or None,
    )
    # Validate JWKS origin and URL using the same strict rules as the bearer verifier.
    OIDCConfiguration(issuer=login.issuer, audience=client_id, jwks_uri=jwks_uri)
    return OIDCBrowserSettings(login, token, jwks_uri, session_cookie, flow_cookie)


@lru_cache(maxsize=1)
def _session_store() -> OIDCSessionStore:
    return OIDCSessionStore()


def _no_store(response) -> None:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"


def _clear_flow_cookie(response, settings: OIDCBrowserSettings) -> None:
    response.delete_cookie(
        settings.flow_cookie_name, path="/identity", secure=True,
        httponly=True, samesite="lax",
    )


def _set_session_cookie(response, settings: OIDCBrowserSettings, session_id: str) -> None:
    response.set_cookie(
        settings.session_cookie_name, session_id,
        max_age=_SESSION_LIFETIME_SECONDS, path="/identity",
        secure=True, httponly=True, samesite="lax",
    )


def _complete_login(settings: OIDCBrowserSettings, callback) -> tuple[OIDCTokenResponse, object]:
    tokens = exchange_authorization_code(
        settings.token_endpoint,
        code=callback.code,
        redirect_uri=settings.login.redirect_uri,
        code_verifier=callback.code_verifier,
    )
    verifier = _verifier_for(
        settings.login.issuer, settings.login.client_id, settings.jwks_uri,
    )
    actor = verifier.verify(tokens.id_token, expected_nonce=callback.nonce)
    return tokens, actor


def _callback_parameters(request: Request) -> tuple[str, str | None, str | None]:
    state_values = request.query_params.getlist("state")
    code_values = request.query_params.getlist("code")
    error_values = request.query_params.getlist("error")
    if len(state_values) != 1 or len(code_values) > 1 or len(error_values) > 1:
        raise OIDCLoginError("OIDC callback parameters are duplicated or missing")
    code = code_values[0] if code_values else None
    error = error_values[0] if error_values else None
    if (code is None) == (error is None):
        raise OIDCLoginError("OIDC callback must contain exactly one code or error")
    return state_values[0], code, error


def _origin_matches(request: Request, settings: OIDCBrowserSettings) -> bool:
    origin = request.headers.get("origin", "")
    try:
        supplied = urlsplit(origin)
        expected = urlsplit(settings.login.redirect_uri)
        return (
            bool(origin) and supplied.scheme == "https"
            and supplied.scheme == expected.scheme
            and supplied.netloc == expected.netloc
            and not supplied.path and not supplied.query and not supplied.fragment
            and not supplied.username and not supplied.password
        )
    except ValueError:
        return False


def create_oidc_browser_router() -> APIRouter:
    router = APIRouter()

    @router.get("/identity/login")
    async def oidc_login():
        try:
            settings = _settings()
            browser_binding = secrets.token_urlsafe(32)
            transaction = transactions.begin(
                settings.login, browser_binding=browser_binding,
            )
        except (ValueError, OIDCLoginError) as error:
            raise HTTPException(status_code=503, detail="OIDC browser login is unavailable") from error
        response = RedirectResponse(transaction.authorization_url, status_code=302)
        response.set_cookie(
            settings.flow_cookie_name, browser_binding,
            max_age=settings.login.transaction_ttl_seconds, path="/identity",
            secure=True, httponly=True, samesite="lax",
        )
        _no_store(response)
        return response

    @router.get("/identity/callback")
    async def oidc_callback(request: Request):
        try:
            settings = _settings()
        except ValueError as error:
            raise HTTPException(status_code=503, detail="OIDC browser login is unavailable") from error
        flow_cookie = request.cookies.get(settings.flow_cookie_name)
        try:
            state, code, provider_error = _callback_parameters(request)
            callback = transactions.consume_callback(
                state=state, code=code, error=provider_error,
                browser_binding=flow_cookie,
            )
            tokens, actor = await asyncio.to_thread(_complete_login, settings, callback)
            session_id, session = await asyncio.to_thread(
                _session_store().create_session,
                issuer=actor.issuer, subject=actor.subject,
                email=actor.email, display_name=actor.display_name,
                refresh_token=tokens.refresh_token,
                lifetime_seconds=_SESSION_LIFETIME_SECONDS,
            )
        except OIDCLoginError:
            response = JSONResponse(
                {"authenticated": False, "error": "OIDC callback was rejected"},
                status_code=400,
            )
            _clear_flow_cookie(response, settings)
            _no_store(response)
            return response
        except (OIDCTokenExchangeError, OIDCVerificationError):
            response = JSONResponse(
                {"authenticated": False, "error": "OIDC authentication failed"},
                status_code=401,
            )
            _clear_flow_cookie(response, settings)
            _no_store(response)
            return response
        except (OIDCSessionError, DataProtectionError, OSError):
            response = JSONResponse(
                {"authenticated": False, "error": "Secure session storage is unavailable"},
                status_code=503,
            )
            _clear_flow_cookie(response, settings)
            _no_store(response)
            return response
        response = JSONResponse(
            {"authenticated": True, "actor": {
                "issuer": session.issuer, "subject": session.subject,
                "email": session.email, "display_name": session.display_name,
            }},
            status_code=200,
        )
        _clear_flow_cookie(response, settings)
        _set_session_cookie(response, settings, session_id)
        _no_store(response)
        return response

    @router.get("/identity/session")
    async def oidc_session(request: Request):
        try:
            settings = _settings()
            session_id = request.cookies.get(settings.session_cookie_name, "")
            session = await asyncio.to_thread(_session_store().get_session, session_id) if session_id else None
        except (ValueError, OIDCSessionError, DataProtectionError, OSError):
            session = None
            settings = None
        if session is None:
            response = JSONResponse({"authenticated": False}, status_code=401)
            if settings is not None:
                response.delete_cookie(
                    settings.session_cookie_name, path="/identity",
                    secure=True, httponly=True, samesite="lax",
                )
            _no_store(response)
            return response
        response = JSONResponse({
            "authenticated": True,
            "actor": {
                "issuer": session.issuer, "subject": session.subject,
                "email": session.email, "display_name": session.display_name,
            },
        })
        _no_store(response)
        return response

    @router.post("/identity/refresh")
    async def oidc_refresh(request: Request):
        try:
            settings = _settings()
        except ValueError as error:
            raise HTTPException(status_code=503, detail="OIDC browser login is unavailable") from error
        if not _origin_matches(request, settings):
            raise HTTPException(status_code=403, detail="Cross-origin refresh is not allowed")
        session_id = request.cookies.get(settings.session_cookie_name, "")
        if not session_id:
            response = JSONResponse({"authenticated": False}, status_code=401)
            _no_store(response)
            return response
        try:
            session = await asyncio.to_thread(
                refresh_browser_session,
                _session_store(), settings.token_endpoint,
                session_id=session_id, extend_seconds=_SESSION_LIFETIME_SECONDS,
            )
        except OIDCReauthenticationRequired:
            response = JSONResponse(
                {"authenticated": False, "error": "Re-authentication required"},
                status_code=401,
            )
            response.delete_cookie(
                settings.session_cookie_name, path="/identity",
                secure=True, httponly=True, samesite="lax",
            )
            _no_store(response)
            return response
        except (OIDCSessionError, DataProtectionError, OSError):
            raise HTTPException(status_code=503, detail="Secure session storage is unavailable")
        response = JSONResponse({
            "authenticated": True,
            "actor": {
                "issuer": session.issuer, "subject": session.subject,
                "email": session.email, "display_name": session.display_name,
            },
        })
        _set_session_cookie(response, settings, session_id)
        _no_store(response)
        return response

    @router.post("/identity/logout")
    async def oidc_logout(request: Request):
        try:
            settings = _settings()
        except ValueError as error:
            raise HTTPException(status_code=503, detail="OIDC browser login is unavailable") from error
        if not _origin_matches(request, settings):
            raise HTTPException(status_code=403, detail="Cross-origin logout is not allowed")
        session_id = request.cookies.get(settings.session_cookie_name, "")
        revoked = False
        if session_id:
            try:
                revoked = await asyncio.to_thread(
                    revoke_browser_session,
                    _session_store(), settings.token_endpoint,
                    session_id=session_id,
                )
            except OIDCTokenExchangeError:
                # Provider-side revocation failed; keep the session so logout can retry.
                raise HTTPException(status_code=503, detail="Provider logout could not be completed")
            except (OIDCSessionError, DataProtectionError, OSError):
                # Do not clear a cookie if durable revocation could not be confirmed.
                raise HTTPException(status_code=503, detail="Secure session storage is unavailable")
        response = JSONResponse({"authenticated": False, "revoked": revoked})
        response.delete_cookie(
            settings.session_cookie_name, path="/identity",
            secure=True, httponly=True, samesite="lax",
        )
        _no_store(response)
        return response

    return router

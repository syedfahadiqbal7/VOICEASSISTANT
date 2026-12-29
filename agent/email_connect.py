"""Desktop loopback OAuth connect flow for read-only email.

Opens the provider consent page in the user's browser and captures the
authorization code on a short-lived localhost listener (the standard installed-
app flow). Exchanges the code for tokens using PKCE and stores them in the
encrypted integration registry. The listener binds to 127.0.0.1 only, is
single-use, and validates the state nonce before accepting a code.
"""
from __future__ import annotations

import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

from agent.email_integration_config import load_client_config, provider_spec, requested_scopes
from agent.email_oauth import EmailOAuthClient, EmailOAuthError, generate_pkce, generate_state
from agent.email_reader import fetch_account_email
from agent.integration_registry import IntegrationConnectionStore


class EmailConnectError(RuntimeError):
    """Sanitized connect-flow failure (never contains tokens or secrets)."""


class _CodeHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        self.server.oauth_code = (query.get("code") or [None])[0]
        self.server.oauth_state = (query.get("state") or [None])[0]
        self.server.oauth_error = (query.get("error") or [None])[0]
        body = (
            b"<html><body style='font-family:sans-serif'>"
            b"<h3>Email connection received.</h3>"
            b"<p>You can close this tab and return to the assistant.</p>"
            b"</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.server.received.set()

    def log_message(self, *args):  # silence default stderr logging
        return


def connect_email(
    provider: str,
    store: IntegrationConnectionStore,
    *,
    timeout: float = 180.0,
    open_browser: Callable[[str], Any] = webbrowser.open,
) -> Dict[str, Any]:
    """Run the loopback consent flow and persist the connection. Returns status."""
    provider = str(provider or "").strip().lower()
    cfg = load_client_config(provider)
    if cfg is None:
        raise EmailConnectError(
            f"{provider} email is not configured. Add OAuth client credentials "
            "(env vars or history/email_integration.json) first."
        )
    spec = provider_spec(provider)
    scopes = requested_scopes(provider)

    server = HTTPServer(("127.0.0.1", 0), _CodeHandler)
    server.received = threading.Event()
    server.oauth_code = None
    server.oauth_state = None
    server.oauth_error = None
    port = server.server_address[1]
    redirect_uri = f"http://localhost:{port}/"

    oauth = EmailOAuthClient(
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        redirect_uri=redirect_uri,
        scopes=tuple(scopes),
        authorize_url=spec["authorize_url"],
        token_url=spec["token_url"],
        extra_auth_params=spec.get("extra_auth_params"),
    )
    state = generate_state()
    verifier, challenge = generate_pkce()
    auth_url = oauth.authorization_url(state=state, code_challenge=challenge)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        try:
            open_browser(auth_url)
        except Exception:
            pass  # user can still open the URL manually
        if not server.received.wait(timeout=timeout):
            raise EmailConnectError("Timed out waiting for the browser consent redirect")
        if server.oauth_error:
            raise EmailConnectError("Authorization was denied or failed in the browser")
        if not server.oauth_code or server.oauth_state != state:
            raise EmailConnectError("Invalid or mismatched authorization response (state check failed)")
        code = server.oauth_code
    finally:
        server.shutdown()
        server.server_close()

    try:
        tokens = oauth.exchange_code(code=code, code_verifier=verifier)
    except EmailOAuthError as error:
        raise EmailConnectError(str(error)) from None

    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise EmailConnectError(
            "No refresh token was returned. Re-consent with offline access "
            "(Google: prompt=consent; Microsoft: offline_access scope)."
        )
    try:
        expires_in = int(tokens.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=max(60, expires_in))).isoformat()

    account_email = fetch_account_email(provider, access_token)
    return store.save_connection(
        provider=provider,
        account_email=account_email,
        scopes=list(scopes),
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
    )

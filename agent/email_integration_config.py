"""OAuth client configuration for read-only email providers.

Client ids/secrets are NEVER committed. They are read from environment
variables first, then from a git-ignored file under history/. Secrets are never
logged or returned in status output. Only read-only mail scopes are requested.

Register your own OAuth app (see MOBILE/email setup guide) and provide:
  * env:  VOICEASSISTANT_GOOGLE_OAUTH_CLIENT_ID / _SECRET
          VOICEASSISTANT_MS_OAUTH_CLIENT_ID / _SECRET
  * or:   history/email_integration.json
            {"google": {"client_id": "...", "client_secret": "..."},
             "microsoft": {"client_id": "...", "client_secret": ""}}

Microsoft desktop (public client) may use an empty client_secret with PKCE.
Google desktop clients supply a client secret; it is sent only to Google's token
endpoint over TLS and is treated as non-public here (kept out of history/ commits).
"""
from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional

from config import BASE_DIR
from agent.storage import load_json

EMAIL_INTEGRATION_FILE = BASE_DIR / "history" / "email_integration.json"

# Read-only provider definitions. Scopes are a subset of the registry allow-list.
PROVIDERS: Dict[str, Dict[str, Any]] = {
    "google": {
        "label": "Google (Gmail)",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "userinfo_url": "https://openidconnect.googleapis.com/v1/userinfo",
        "messages_url": "https://gmail.googleapis.com/gmail/v1/users/me/messages",
        "scopes": [
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/gmail.readonly",
        ],
        # Opt-in WRITE scope (see requested_scopes): off unless the user enables
        # email send, because sending mail is a real outbound capability.
        "send_scope": "https://www.googleapis.com/auth/gmail.send",
        # access_type=offline + prompt=consent are required to receive a refresh token.
        "extra_auth_params": {"access_type": "offline", "prompt": "consent"},
        "env": ("VOICEASSISTANT_GOOGLE_OAUTH_CLIENT_ID", "VOICEASSISTANT_GOOGLE_OAUTH_CLIENT_SECRET"),
    },
    "microsoft": {
        "label": "Microsoft (Outlook)",
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "userinfo_url": "https://graph.microsoft.com/v1.0/me",
        "messages_url": "https://graph.microsoft.com/v1.0/me/messages",
        "scopes": [
            "openid",
            "profile",
            "email",
            "offline_access",
            "User.Read",
            "Mail.Read",
        ],
        "send_scope": "Mail.Send",
        "extra_auth_params": {},
        "env": ("VOICEASSISTANT_MS_OAUTH_CLIENT_ID", "VOICEASSISTANT_MS_OAUTH_CLIENT_SECRET"),
    },
}


class EmailIntegrationConfigError(RuntimeError):
    """Raised when an email provider is not configured."""


def supported_providers() -> tuple[str, ...]:
    return tuple(PROVIDERS)


def _load_file_config() -> Mapping[str, Any]:
    try:
        data = load_json(EMAIL_INTEGRATION_FILE, default={}, encrypt=False)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def load_client_config(provider: str) -> Optional[Dict[str, str]]:
    """Return {client_id, client_secret} for a provider, or None if unconfigured.

    client_secret may be an empty string for a Microsoft public (PKCE) client.
    """
    provider = str(provider or "").strip().lower()
    spec = PROVIDERS.get(provider)
    if spec is None:
        raise ValueError("Provider must be one of: " + ", ".join(PROVIDERS))

    env_id, env_secret = spec["env"]
    client_id = (os.getenv(env_id) or "").strip()
    client_secret = (os.getenv(env_secret) or "").strip()

    if not client_id:
        file_cfg = _load_file_config().get(provider)
        if isinstance(file_cfg, Mapping):
            client_id = str(file_cfg.get("client_id") or "").strip()
            client_secret = str(file_cfg.get("client_secret") or "").strip()

    if not client_id:
        return None
    if len(client_id) > 256 or len(client_secret) > 4096:
        raise EmailIntegrationConfigError("Configured OAuth client id or secret is too long")
    return {"client_id": client_id, "client_secret": client_secret}


def provider_spec(provider: str) -> Dict[str, Any]:
    provider = str(provider or "").strip().lower()
    spec = PROVIDERS.get(provider)
    if spec is None:
        raise ValueError("Provider must be one of: " + ", ".join(PROVIDERS))
    return spec


def send_enabled() -> bool:
    """True when the user has opted in to email send (off by default).

    Sending mail is a real outbound capability the project keeps disabled unless
    explicitly turned on with VOICEASSISTANT_EMAIL_ENABLE_SEND=1 (or true/yes).
    """
    return (os.getenv("VOICEASSISTANT_EMAIL_ENABLE_SEND") or "").strip().lower() in {"1", "true", "yes", "on"}


def requested_scopes(provider: str) -> list[str]:
    """Scopes to request at connect time: read-only, plus send when opted in."""
    spec = provider_spec(provider)
    scopes = list(spec["scopes"])
    if send_enabled() and spec.get("send_scope") and spec["send_scope"] not in scopes:
        scopes.append(spec["send_scope"])
    return scopes

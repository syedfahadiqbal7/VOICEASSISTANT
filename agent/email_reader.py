"""Read-only mail adapter for Google (Gmail) and Microsoft (Graph).

Only read-only endpoints are called. Access tokens are refreshed through the
OAuth client and the refreshed token is written back to the encrypted
integration store. Responses are size-bounded and errors are sanitized so no
token material is ever surfaced. Nothing here can modify or delete mail.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

from agent.email_integration_config import load_client_config, provider_spec
from agent.email_oauth import EmailOAuthClient
from agent.integration_registry import IntegrationConnectionStore

_TIMEOUT = (3.05, 20.0)
_MAX_RESPONSE_BYTES = 512 * 1024
_REFRESH_BUFFER = timedelta(seconds=90)


class EmailReaderError(RuntimeError):
    """Sanitized read-only mail access failure (never contains tokens)."""


def _oauth_client(provider: str) -> EmailOAuthClient:
    cfg = load_client_config(provider)
    if cfg is None:
        raise EmailReaderError(f"{provider} email is not configured; add OAuth client credentials")
    spec = provider_spec(provider)
    return EmailOAuthClient(
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        redirect_uri="http://localhost/",  # placeholder; refresh does not use a redirect
        scopes=tuple(spec["scopes"]),
        authorize_url=spec["authorize_url"],
        token_url=spec["token_url"],
        extra_auth_params=spec.get("extra_auth_params"),
    )


def connected_email_provider(store: IntegrationConnectionStore) -> Optional[str]:
    """Return the id of a provider connected with the email capability, if any."""
    for status in store.list_status():
        if status["connected"] and "email" in status["capabilities"]:
            return status["provider"]
    return None


def ensure_access_token(store: IntegrationConnectionStore, provider: str) -> str:
    """Return a valid access token, refreshing and persisting it if needed."""
    connection = store.get_connection(provider)
    if connection is None:
        raise EmailReaderError(f"{provider} email is not connected")
    expires_at = datetime.fromisoformat(str(connection["expires_at"]).replace("Z", "+00:00"))
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) + _REFRESH_BUFFER < expires_at:
        return connection["access_token"]

    # Token expired or about to: refresh and persist.
    data = _oauth_client(provider).refresh(connection["refresh_token"])
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise EmailReaderError("Token refresh returned no access token")
    expires_in = data.get("expires_in", 3600)
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        seconds = 3600
    new_expiry = datetime.now(timezone.utc) + timedelta(seconds=max(60, seconds))
    # Google keeps the same refresh token on refresh; Microsoft may rotate it.
    new_refresh = data.get("refresh_token") if isinstance(data.get("refresh_token"), str) else None
    store.save_connection(
        provider=provider,
        account_email=connection["account_email"],
        scopes=connection["scopes"],
        access_token=access_token,
        refresh_token=new_refresh or connection["refresh_token"],
        expires_at=new_expiry.isoformat(),
    )
    return access_token


def _get_json(url: str, access_token: str, params: Optional[Dict[str, Any]] = None,
              session: Optional[requests.Session] = None) -> Dict[str, Any]:
    sess = session or requests
    response = None
    try:
        response = sess.get(
            url,
            headers={"authorization": f"Bearer {access_token}", "accept": "application/json"},
            params=params or {},
            timeout=_TIMEOUT,
            allow_redirects=False,
            stream=True,
            verify=True,
        )
        if response.status_code != 200:
            raise EmailReaderError("Mail provider rejected the read-only request")
        raw = response.raw.read(_MAX_RESPONSE_BYTES + 1, decode_content=True)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise EmailReaderError("Mail provider response exceeded the size limit")
        import json as _json
        data = _json.loads(raw.decode("utf-8", errors="strict"))
    except EmailReaderError:
        raise
    except (requests.RequestException, ValueError, UnicodeDecodeError):
        raise EmailReaderError("Mail provider request failed; check connectivity") from None
    finally:
        if response is not None:
            response.close()
    return data if isinstance(data, dict) else {}


def fetch_account_email(provider: str, access_token: str,
                        session: Optional[requests.Session] = None) -> str:
    spec = provider_spec(provider)
    data = _get_json(spec["userinfo_url"], access_token, session=session)
    if provider == "google":
        email = data.get("email")
    else:
        email = data.get("mail") or data.get("userPrincipalName")
    if not isinstance(email, str) or "@" not in email:
        raise EmailReaderError("Could not determine the connected account email")
    return email.strip()


def fetch_recent_messages(provider: str, access_token: str, *, query: str = "",
                          max_messages: int = 15, newer_than_days: int = 2,
                          session: Optional[requests.Session] = None) -> List[Dict[str, str]]:
    """Return a bounded list of {sender, subject, received, snippet}, read-only.

    ``query`` is an optional sender/keyword filter. For Google it is merged into
    the Gmail search expression (e.g. ``from:indeed.com`` or a plain term). For
    Microsoft Graph, which the briefing path does not use with a query, it is
    applied as a case-insensitive substring filter over sender/subject/preview
    of the most recent messages. An empty query leaves behaviour unchanged.
    """
    spec = provider_spec(provider)
    max_messages = max(1, min(int(max_messages), 25))
    query = str(query or "").strip()
    if provider == "google":
        gmail_q = f"newer_than:{int(newer_than_days)}d"
        if query:
            gmail_q = f"{query} {gmail_q}"
        listing = _get_json(
            spec["messages_url"], access_token,
            params={"q": gmail_q, "maxResults": max_messages},
            session=session,
        )
        results: List[Dict[str, str]] = []
        for ref in (listing.get("messages") or [])[:max_messages]:
            mid = ref.get("id") if isinstance(ref, dict) else None
            if not mid:
                continue
            msg = _get_json(
                f"{spec['messages_url']}/{mid}", access_token,
                params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]},
                session=session,
            )
            headers = {h.get("name", "").lower(): h.get("value", "")
                       for h in (msg.get("payload", {}).get("headers") or []) if isinstance(h, dict)}
            results.append({
                "sender": headers.get("from", ""),
                "subject": headers.get("subject", ""),
                "received": headers.get("date", ""),
                "snippet": msg.get("snippet", "") or "",
            })
        return results

    # Microsoft Graph
    data = _get_json(
        spec["messages_url"], access_token,
        params={
            "$top": max_messages,
            "$select": "subject,sender,receivedDateTime,bodyPreview",
            "$orderby": "receivedDateTime desc",
        },
        session=session,
    )
    results = []
    for msg in (data.get("value") or [])[:max_messages]:
        if not isinstance(msg, dict):
            continue
        sender = ""
        addr = (msg.get("sender") or {}).get("emailAddress") if isinstance(msg.get("sender"), dict) else None
        if isinstance(addr, dict):
            sender = addr.get("address") or addr.get("name") or ""
        results.append({
            "sender": sender,
            "subject": msg.get("subject", "") or "",
            "received": msg.get("receivedDateTime", "") or "",
            "snippet": msg.get("bodyPreview", "") or "",
        })
    if query:
        needle = query.lower()
        results = [
            r for r in results
            if needle in f"{r['sender']} {r['subject']} {r['snippet']}".lower()
        ]
    return results

"""Approval-gated email SEND adapter for Google (Gmail) and Microsoft (Graph).

This is the ONLY module in the project that can send mail, and it exists solely
to let the user send a reply they have explicitly approved at the security gate
(via the ``email_send`` tool). It is deliberately minimal: send one plain-text
message to one recipient; no bulk send, no attachments, no HTML, no mailbox
mutation beyond the send itself.

SECURITY / SCOPE
----------------
Sending requires a WRITE OAuth scope (Gmail ``gmail.send`` / Graph ``Mail.Send``)
that the project does not request by default. ``send_capable_provider`` returns a
provider only when the connection actually holds that scope, so an un-upgraded
read-only connection fails with a clear "reconnect with send permission" message
instead of a raw 403. Tokens stay in the host and never appear in errors.
"""
from __future__ import annotations

import base64
import re
from email.message import EmailMessage
from typing import Any, Optional

import requests

from agent.email_integration_config import provider_spec
from agent.email_reader import ensure_access_token
from agent.integration_registry import IntegrationConnectionStore

_TIMEOUT = (3.05, 30.0)
_EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$")
_MAX_SUBJECT = 400
_MAX_BODY = 50_000

# Write scopes that enable sending (must be allow-listed in the integration
# registry and requested at connect time to be present on a connection).
SEND_SCOPES = {
    "google": "https://www.googleapis.com/auth/gmail.send",
    "microsoft": "Mail.Send",
}
_SEND_ENDPOINT = {
    "google": "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
    "microsoft": "https://graph.microsoft.com/v1.0/me/sendMail",
}


class EmailSendError(RuntimeError):
    """Sanitized send failure (never contains tokens or secrets)."""


def send_capable_provider(store: IntegrationConnectionStore) -> Optional[str]:
    """Return a connected provider that holds the send scope, else None."""
    for status in store.list_status():
        if not status.get("connected"):
            continue
        provider = status["provider"]
        scope = SEND_SCOPES.get(provider)
        if scope and scope in (status.get("scopes") or []):
            return provider
    return None


def account_email(store: IntegrationConnectionStore, provider: str) -> str:
    try:
        return store.get_status(provider).get("account_email") or ""
    except Exception:
        return ""


def _validate(to: str, subject: str, body: str) -> None:
    if not isinstance(to, str) or not _EMAIL_RE.fullmatch(to.strip()) or len(to) > 254:
        raise EmailSendError("Recipient address is missing or invalid")
    if "\n" in subject or "\r" in subject:
        raise EmailSendError("Subject must be a single line")
    if not subject.strip():
        raise EmailSendError("Subject is empty")
    if len(subject) > _MAX_SUBJECT:
        raise EmailSendError("Subject is too long")
    if not body.strip():
        raise EmailSendError("Message body is empty")
    if len(body) > _MAX_BODY:
        raise EmailSendError("Message body is too long")


def send_email(provider: str, access_token: str, to: str, subject: str, body: str,
               *, from_addr: str = "", session: Optional[requests.Session] = None) -> dict:
    """Send one plain-text message. Returns {sent, provider, to}. Raises on failure."""
    provider = str(provider or "").strip().lower()
    if provider not in _SEND_ENDPOINT:
        raise EmailSendError("Provider must be google or microsoft")
    to = (to or "").strip()
    subject = (subject or "").strip()
    body = body or ""
    _validate(to, subject, body)
    http = session or requests

    try:
        if provider == "google":
            msg = EmailMessage()
            msg["To"] = to
            msg["Subject"] = subject
            if from_addr:
                msg["From"] = from_addr
            msg.set_content(body)
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
            resp = http.post(
                _SEND_ENDPOINT["google"],
                headers={"authorization": f"Bearer {access_token}",
                         "content-type": "application/json"},
                json={"raw": raw}, timeout=_TIMEOUT,
            )
        else:  # microsoft
            payload = {
                "message": {
                    "subject": subject,
                    "body": {"contentType": "Text", "content": body},
                    "toRecipients": [{"emailAddress": {"address": to}}],
                },
                "saveToSentItems": True,
            }
            resp = http.post(
                _SEND_ENDPOINT["microsoft"],
                headers={"authorization": f"Bearer {access_token}",
                         "content-type": "application/json"},
                json=payload, timeout=_TIMEOUT,
            )
    except requests.RequestException as error:
        raise EmailSendError(f"Network error while sending: {type(error).__name__}") from None

    if resp.status_code in (200, 201, 202):
        return {"sent": True, "provider": provider, "to": to}
    if resp.status_code in (401, 403):
        raise EmailSendError(
            "The mailbox is not authorized to send. Reconnect it and grant send "
            "permission (Gmail: gmail.send; Microsoft: Mail.Send)."
        )
    raise EmailSendError(f"Sending failed (HTTP {resp.status_code})")


def send_reply(store: IntegrationConnectionStore, to: str, subject: str, body: str) -> dict:
    """Resolve a send-capable provider + token and send. Used by the email_send tool."""
    provider = send_capable_provider(store)
    if not provider:
        raise EmailSendError(
            "No mailbox is connected with send permission. Connect email with send "
            "access first (it is off by default and requires your consent)."
        )
    token = ensure_access_token(store, provider)
    from_addr = account_email(store, provider)
    _ = provider_spec(provider)  # ensures the provider is configured
    return send_email(provider, token, to, subject, body, from_addr=from_addr)

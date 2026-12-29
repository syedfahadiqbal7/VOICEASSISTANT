"""Host-side, approval-gated email SEND tool (Career Phase 3).

``email_send`` sends one plain-text reply to one recipient. It is a MUTATING tool:
every call passes through the host security gate (an approval dialog showing the
recipient and subject) before anything is sent, and it is never auto-approved on a
schedule. It only works once the user has connected a mailbox WITH send permission
(off by default — see agent/email_integration_config.send_enabled); otherwise it
returns a clear, non-fatal message explaining how to enable it.

OAuth tokens stay in the host and never appear in output. There is no bulk send,
no attachments and no HTML.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .base import BaseTool

_MAX_SUBJECT = 400
_MAX_BODY = 50_000


class EmailSendTool(BaseTool):
    """Send one approved plain-text email reply (gated)."""

    def __init__(self, store_factory: Optional[Callable[[], Any]] = None):
        self._store_factory = store_factory
        self._store = None

    @property
    def name(self) -> str:
        return "email_send"

    @property
    def description(self) -> str:
        return ("Send ONE plain-text email reply to one recipient. Use only to send a "
                "reply the user has reviewed (e.g. a recruiter_triage draft). This is "
                "gated: the user must approve each send. Requires a mailbox connected "
                "with send permission.")

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Recipient email address (the recruiter's own address)."},
                "subject": {"type": "string", "description": "Subject line (single line)."},
                "body": {"type": "string", "description": "Plain-text message body."},
            },
            "required": ["to", "subject", "body"],
        }

    @property
    def help(self) -> Dict[str, str]:
        return {
            "summary": "Send one approved plain-text email reply (gated).",
            "usage": "email_send(to='jane@acme.com', subject='Re: Interview', body='Hi Jane, ...')",
            "examples": "Send the drafted reply to the recruiter after I review it.",
        }

    def _get_store(self):
        if self._store is None:
            if self._store_factory is not None:
                self._store = self._store_factory()
            else:
                from agent.integration_registry import IntegrationConnectionStore
                self._store = IntegrationConnectionStore()
        return self._store

    def execute(self, to: str = "", subject: str = "", body: str = "", **_ignored) -> Dict[str, Any]:
        from agent.email_sender import EmailSendError, send_reply

        to = str(to or "").strip()
        subject = str(subject or "").strip()
        body = str(body or "")
        if not to or not subject or not body.strip():
            return {"content": "email_send needs a recipient, a subject and a body.", "is_error": True}
        if len(subject) > _MAX_SUBJECT or len(body) > _MAX_BODY:
            return {"content": "The subject or body is too long to send.", "is_error": True}

        try:
            store = self._get_store()
        except Exception:
            return {"content": "The email connection store is unavailable, so I can't send.",
                    "is_error": True}

        try:
            result = send_reply(store, to, subject, body)
        except EmailSendError as error:
            return {"content": f"Could not send: {error}", "is_error": True}
        except Exception:
            return {"content": "Could not send the email due to an unexpected error.", "is_error": True}

        return {"content": f"Email sent to {result['to']} via {result['provider']}: {subject}"}

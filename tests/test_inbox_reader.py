"""Regression tests for the on-demand read-only inbox reader tool.

Covers the host-side `read_inbox` tool (metadata, not-connected handling,
argument clamping/passthrough, error sanitisation, the formatted output and its
untrusted-data label, and registry wiring) plus the query filtering added to the
Gmail and Microsoft Graph read adapters. Live OAuth and real inbox reads need the
user's own OAuth app and are out of scope here — everything is mocked.
"""
from __future__ import annotations

import json

import pytest

from agent import email_reader
from agent.email_reader import EmailReaderError
from tools.inbox_reader import InboxReaderTool


# --- Fake HTTP plumbing (mirrors test_email_integration) -------------------

class _Raw:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, n: int, decode_content: bool = True) -> bytes:
        return self._body


class _Resp:
    def __init__(self, status: int, body):
        self.status_code = status
        self.raw = _Raw(json.dumps(body).encode("utf-8"))

    def close(self):
        pass


class _Session:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return self._responses.pop(0)


class _FakeStore:
    """Stands in for IntegrationConnectionStore; only list_status is consulted."""

    def __init__(self, statuses):
        self._statuses = statuses

    def list_status(self):
        return list(self._statuses)


# --- Tool metadata ---------------------------------------------------------

def test_tool_schema_is_read_only_and_optional():
    tool = InboxReaderTool()
    assert tool.name == "read_inbox"
    schema = tool.to_openai_schema()["function"]
    props = schema["parameters"]["properties"]
    assert set(props) == {"query", "max_results", "newer_than_days"}
    assert schema["parameters"].get("required", []) == []
    desc = tool.description.lower()
    assert "read-only" in desc or "read only" in desc
    assert "send" in desc  # the "can never send/reply/delete" guarantee


# --- Not connected ---------------------------------------------------------

def test_not_connected_returns_connect_hint():
    tool = InboxReaderTool(store_factory=lambda: _FakeStore([]))
    out = tool.execute(query="indeed")
    assert out["is_error"] is False
    assert "connect email" in out["content"].lower()


# --- Successful read (adapters monkeypatched) ------------------------------

def _patch_connected(monkeypatch, provider="google"):
    monkeypatch.setattr(email_reader, "connected_email_provider", lambda store: provider)
    monkeypatch.setattr(email_reader, "ensure_access_token", lambda store, p: "AT")


def test_successful_read_formats_list_and_marks_untrusted(monkeypatch):
    _patch_connected(monkeypatch)
    captured = {}

    def fake_fetch(provider, token, *, query, max_messages, newer_than_days, session=None):
        captured.update(provider=provider, query=query,
                        max_messages=max_messages, newer_than_days=newer_than_days)
        return [{"sender": "jobs@indeed.com", "subject": "New job match",
                 "received": "Mon, 1 Jan 2026", "snippet": "A role for you"}]

    monkeypatch.setattr(email_reader, "fetch_recent_messages", fake_fetch)
    out = InboxReaderTool(store_factory=lambda: object()).execute(
        query="indeed", max_results=5, newer_than_days=1)

    assert out["is_error"] is False
    assert captured == {"provider": "google", "query": "indeed",
                        "max_messages": 5, "newer_than_days": 1}
    body = out["content"]
    assert "UNTRUSTED" in body
    assert "New job match" in body and "jobs@indeed.com" in body and "A role for you" in body


def test_arguments_are_clamped(monkeypatch):
    _patch_connected(monkeypatch)
    captured = {}

    def fake_fetch(provider, token, *, query, max_messages, newer_than_days, session=None):
        captured.update(max_messages=max_messages, newer_than_days=newer_than_days)
        return []

    monkeypatch.setattr(email_reader, "fetch_recent_messages", fake_fetch)
    out = InboxReaderTool(store_factory=lambda: object()).execute(
        max_results=999, newer_than_days=999)
    assert captured == {"max_messages": 25, "newer_than_days": 30}
    assert out["is_error"] is False  # "no emails found" is not a tool error


def test_reader_error_is_sanitised_not_tool_error(monkeypatch):
    monkeypatch.setattr(email_reader, "connected_email_provider", lambda store: "microsoft")

    def boom(store, provider):
        raise EmailReaderError("Mail provider rejected the read-only request")

    monkeypatch.setattr(email_reader, "ensure_access_token", boom)
    out = InboxReaderTool(store_factory=lambda: object()).execute()
    assert out["is_error"] is False
    assert "microsoft" in out["content"]


# --- Adapter query filtering ----------------------------------------------

def test_gmail_query_is_merged_into_search_expression():
    sess = _Session([
        _Resp(200, {"messages": [{"id": "m1"}]}),
        _Resp(200, {"snippet": "s", "payload": {"headers": [
            {"name": "From", "value": "jobs@indeed.com"},
            {"name": "Subject", "value": "Match"}]}}),
    ])
    email_reader.fetch_recent_messages(
        "google", "AT", query="from:indeed.com", max_messages=5,
        newer_than_days=1, session=sess)
    q = sess.calls[0][2]["params"]["q"]
    assert "from:indeed.com" in q and "newer_than:1d" in q


def test_graph_query_filters_client_side():
    sess = _Session([_Resp(200, {"value": [
        {"subject": "Indeed job", "sender": {"emailAddress": {"address": "jobs@indeed.com"}},
         "receivedDateTime": "2026-01-02T09:00:00Z", "bodyPreview": "a"},
        {"subject": "Bank statement", "sender": {"emailAddress": {"address": "no-reply@bank.com"}},
         "receivedDateTime": "2026-01-02T08:00:00Z", "bodyPreview": "b"},
    ]})])
    items = email_reader.fetch_recent_messages(
        "microsoft", "AT", query="indeed", max_messages=10, session=sess)
    assert len(items) == 1 and items[0]["sender"] == "jobs@indeed.com"


def test_graph_without_query_returns_all():
    sess = _Session([_Resp(200, {"value": [
        {"subject": "A", "sender": {"emailAddress": {"address": "a@x.com"}},
         "receivedDateTime": "2026-01-02T09:00:00Z", "bodyPreview": "a"},
        {"subject": "B", "sender": {"emailAddress": {"address": "b@x.com"}},
         "receivedDateTime": "2026-01-02T08:00:00Z", "bodyPreview": "b"},
    ]})])
    items = email_reader.fetch_recent_messages("microsoft", "AT", max_messages=10, session=sess)
    assert len(items) == 2


# --- Registry wiring -------------------------------------------------------

def test_read_inbox_is_a_registered_default_tool(monkeypatch):
    from agent.tool_registry import ToolRegistry
    monkeypatch.setattr(ToolRegistry, "_load_plugins", lambda self: None)
    reg = ToolRegistry(dry_run=True)
    assert reg.get("read_inbox") is not None
    names = [s["function"]["name"] for s in reg.get_openai_schemas()]
    assert "read_inbox" in names


# --- Deterministic meta-command parsing (no model, no network) -------------

def _cm():
    # Build without __init__: the parsing helpers use only class attrs + re.
    from agent.conversation_manager import ConversationManager
    return ConversationManager.__new__(ConversationManager)


def test_inbox_request_is_detected():
    cm = _cm()
    for phrase in (
        "list all emails from my gmail received by indeed",
        "show my recent emails",
        "check my inbox",
        "any emails from indeed today",
        "read my latest emails",
        "show me saved messages from somi",   # "messages from X", no "email" word
        "any messages from somi",
    ):
        assert cm._is_inbox_list_request(phrase) is True, phrase


def test_non_inbox_phrases_are_ignored():
    cm = _cm()
    for phrase in (
        "send an email to bob",
        "email status",
        "connect email google",
        "disconnect email google",
        "how do i read my email",
        "what is the weather today",
        "delete my emails",
        "show me the error messages",        # non-email "messages"
        "show me the commit messages",
        "read the console log messages",
        "show my whatsapp messages",
    ):
        assert cm._is_inbox_list_request(phrase) is False, phrase


def test_inbox_query_extraction():
    cm = _cm()
    assert cm._extract_inbox_query("list all emails from my gmail received by indeed") == "indeed"
    assert cm._extract_inbox_query("show my recent emails") == ""
    assert cm._extract_inbox_query("any emails from my bank") == "bank"
    assert cm._extract_inbox_query("show me saved messages from somi") == "somi"

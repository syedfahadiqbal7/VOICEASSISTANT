from datetime import datetime, timedelta, timezone

import pytest

from agent.data_protection import DataProtectionError, is_encrypted_bytes
from security.engagement_store import SecurityEngagementStore
from security.scan_scope import AuthorizedScanScope


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _scope(**overrides):
    values = {
        "workspace_id": "internal-security",
        "engagement_id": "eng-persist-001",
        "authorized_by": "desktop-owner",
        "authorization_reference": "CHANGE-9876",
        "starts_at": NOW - timedelta(minutes=5),
        "expires_at": NOW + timedelta(hours=2),
        "allowed_scan_types": ("static_code", "web_passive"),
        "allowed_domains": ("staging.example.test",),
        "allowed_networks": ("10.40.0.0/16",),
        "repository_roots": (),
        "allow_production": False,
    }
    values.update(overrides)
    return AuthorizedScanScope(**values)


def _store(tmp_path):
    return SecurityEngagementStore(tmp_path / "security_engagements.json")


def test_create_persists_encrypted_authorization_and_reloads_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "71" * 32)
    store = _store(tmp_path)
    record_id = store.create(_scope(), now=NOW)

    assert len(record_id) == 32
    assert is_encrypted_bytes(store.path.read_bytes())
    loaded = _store(tmp_path).get("eng-persist-001")
    assert loaded == _scope()
    assert store.list_engagements()[0]["engagement_id"] == "eng-persist-001"
    assert "authorization_reference" not in store.list_engagements()[0]


def test_duplicate_engagement_ids_are_rejected_without_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "72" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)
    before = store.path.read_bytes()

    with pytest.raises(ValueError, match="already exists"):
        store.create(_scope(), now=NOW)

    assert store.path.read_bytes() == before


def test_revocation_is_immediate_audited_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "73" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)

    assert store.get("eng-persist-001") is not None
    assert store.revoke("eng-persist-001", actor="desktop-owner", reason="Change window closed")
    assert store.get("eng-persist-001") is None
    assert store.get("eng-persist-001", include_revoked=True) is not None
    assert store.revoke("eng-persist-001", actor="desktop-owner", reason="Repeated request") is False

    events = store.audit_events()
    assert [event["action"] for event in events] == ["engagement_created", "engagement_revoked"]
    assert events[1]["previous_hash"] == events[0]["event_hash"]


def test_inactive_authorization_cannot_be_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "74" * 32)
    store = _store(tmp_path)
    expired = _scope(starts_at=NOW - timedelta(hours=3), expires_at=NOW - timedelta(minutes=1))
    with pytest.raises(ValueError, match="not currently active"):
        store.create(expired, now=NOW)
    assert not store.path.exists()


def test_tampered_audit_chain_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "75" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)
    raw = __import__("agent.storage", fromlist=["load_json"]).load_json(store.path)
    raw["events"][0]["reason"] = "rewritten approval"
    __import__("agent.storage", fromlist=["atomic_write_json"]).atomic_write_json(store.path, raw, encrypt=True)

    with pytest.raises(ValueError, match="audit chain"):
        store.audit_events()


def test_wrong_encryption_key_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "76" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "77" * 32)

    with pytest.raises(DataProtectionError):
        store.list_engagements()



def test_malformed_persisted_scope_collections_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "78" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)
    raw = __import__("agent.storage", fromlist=["load_json"]).load_json(store.path)
    raw["engagements"][0]["allowed_domains"] = "staging.example.test"
    __import__("agent.storage", fromlist=["atomic_write_json"]).atomic_write_json(store.path, raw, encrypt=True)

    with pytest.raises(ValueError, match="invalid"):
        store.get("eng-persist-001")


def test_malformed_audit_event_fields_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "79" * 32)
    store = _store(tmp_path)
    store.create(_scope(), now=NOW)
    raw = __import__("agent.storage", fromlist=["load_json"]).load_json(store.path)
    raw["events"][0]["actor"] = None
    __import__("agent.storage", fromlist=["atomic_write_json"]).atomic_write_json(store.path, raw, encrypt=True)

    with pytest.raises(ValueError, match="audit event"):
        store.audit_events()

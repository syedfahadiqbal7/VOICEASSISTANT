"""Unit tests for the workspace-scoped marketing campaign store."""
from __future__ import annotations

import base64

import pytest

from agent.data_protection import is_encrypted_bytes
from agent.marketing_campaigns import (
    MarketingAuthorizationError,
    MarketingCampaignStore,
    MarketingStateError,
)

WID = "ws123"
ACTOR = "a" * 64


def _store(tmp_path, monkeypatch, *, allow=True, record=None):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", base64.urlsafe_b64encode(b"M" * 32).decode())

    def authorize(workspace_id, actor_id, action):
        if record is not None:
            record.append(action)
        return allow

    return MarketingCampaignStore(tmp_path / "marketing.json", authorize_workspace=authorize)


def test_create_list_get_roundtrip(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    created = store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="Launch",
                                    subject="Hi", body="Body")
    assert created["status"] == "draft" and created["created_by"] == ACTOR
    got = store.get_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"])
    assert got["name"] == "Launch"
    assert [record["id"] for record in store.list_campaigns(workspace_id=WID, actor_id=ACTOR)] == [created["id"]]


def test_send_requires_subject_and_body_and_is_terminal(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    created = store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="Launch")
    with pytest.raises(MarketingStateError, match="subject and body"):
        store.send_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"])
    store.update_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"], subject="S", body="B")
    sent = store.send_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"])
    assert sent["status"] == "sent" and sent["sent_by"] == ACTOR and sent["sent_at"]
    with pytest.raises(MarketingStateError):
        store.send_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"])
    with pytest.raises(MarketingStateError):
        store.update_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"], subject="X")


def test_authorization_is_mandatory_and_denies(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, allow=False)
    with pytest.raises(MarketingAuthorizationError):
        store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="Launch")


def test_actions_passed_to_authorization_hook(tmp_path, monkeypatch):
    calls: list[str] = []
    store = _store(tmp_path, monkeypatch, record=calls)
    created = store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="Launch", subject="S", body="B")
    store.list_campaigns(workspace_id=WID, actor_id=ACTOR)
    store.send_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id=created["id"])
    assert "marketing.campaign.create" in calls
    assert "marketing.campaigns.read" in calls
    assert "marketing.campaign.send" in calls


def test_unknown_campaign_and_bad_channel(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    with pytest.raises(KeyError):
        store.get_campaign(workspace_id=WID, actor_id=ACTOR, campaign_id="missing")
    with pytest.raises(ValueError):
        store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="X", channel="sms")


def test_campaign_content_is_encrypted_at_rest(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    store.create_campaign(workspace_id=WID, actor_id=ACTOR, name="SecretCampaign", subject="S", body="B")
    raw = (tmp_path / "marketing.json").read_bytes()
    assert is_encrypted_bytes(raw)
    assert b"SecretCampaign" not in raw

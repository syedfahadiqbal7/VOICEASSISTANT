"""Regression tests for the integration-free local automations.

These automations run entirely on the local model (plus optional profile
preferences). The contract that must not regress:
  * every automation's recurrence is a valid schedulable calendar rule,
  * the profile store accepts and round-trips their enable/time settings,
  * prompt builders validate required profile fields, and
  * registration/setting-key maps stay consistent across the app.
"""
from __future__ import annotations

import pytest

from agent.calendar_recurrence import validate_calendar_recurrence
from agent.simple_automations import (
    SIMPLE_AUTOMATIONS,
    SIMPLE_AUTOMATIONS_BY_ID,
    REGISTERED_LOCAL_AUTOMATION_IDS,
    local_automation_setting_keys,
)
from agent.user_profile import DEFAULT_PROFILE, UserProfileStore


def test_registry_recurrences_are_schedulable():
    for auto in SIMPLE_AUTOMATIONS:
        rule = auto.recurrence(local_time=auto.default_time, timezone="Asia/Dubai")
        # Must not raise: the scheduler rejects anything else at enable time.
        validate_calendar_recurrence(rule)
        if auto.frequency == "weekly":
            assert rule["weekdays"] and all(0 <= d <= 6 for d in rule["weekdays"])
        if auto.frequency == "monthly":
            assert 1 <= rule["day_of_month"] <= 31


def test_registered_ids_and_setting_keys_are_consistent():
    keys = local_automation_setting_keys()
    # The two calendar reminders plus the four generative automations.
    assert "birthday_reminders" in keys and "daily_language_lesson" in keys
    for auto in SIMPLE_AUTOMATIONS:
        assert keys[auto.id] == auto.setting_key
        assert auto.id in REGISTERED_LOCAL_AUTOMATION_IDS
    assert set(keys) == set(REGISTERED_LOCAL_AUTOMATION_IDS)


def test_new_settings_default_disabled_in_schema():
    settings = DEFAULT_PROFILE["settings"]
    for auto in SIMPLE_AUTOMATIONS:
        assert settings[auto.setting_key] is False
        assert settings[auto.time_key] == auto.default_time


def test_build_messages_use_profile_data_and_guard_missing_fields():
    sample = {
        "lifestyle": {
            "cuisines": ["Pakistani", "Italian"],
            "meal_preferences": ["halal", "no pork"],
            "workout_preferences": ["home bodyweight", "20 minutes"],
        }
    }
    for auto in SIMPLE_AUTOMATIONS:
        messages = auto.build_messages(sample)
        assert isinstance(messages, list) and len(messages) == 2
        assert messages[0]["role"] == "system" and messages[1]["role"] == "user"

    # Automations that need profile fields must refuse to run without them.
    with pytest.raises(ValueError):
        SIMPLE_AUTOMATIONS_BY_ID["weekly_workout_plan"].build_messages(
            {"lifestyle": {"workout_preferences": []}}
        )
    with pytest.raises(ValueError):
        SIMPLE_AUTOMATIONS_BY_ID["weekly_dinners_grocery"].build_messages(
            {"lifestyle": {"cuisines": [], "meal_preferences": []}}
        )


def test_profile_store_round_trips_enabled_automations(tmp_path):
    store = UserProfileStore(tmp_path / "profile.json")
    updates = {
        "settings": {
            "personal_automations_enabled": True,
            "timezone": "Asia/Dubai",
        },
        "lifestyle": {
            "cuisines": ["Pakistani"],
            "meal_preferences": ["halal"],
            "workout_preferences": ["home bodyweight"],
        },
    }
    for auto in SIMPLE_AUTOMATIONS:
        updates["settings"][auto.setting_key] = True
        updates["settings"][auto.time_key] = auto.default_time
    store.update_profile(updates)

    reloaded = UserProfileStore(tmp_path / "profile.json").get_profile()
    for auto in SIMPLE_AUTOMATIONS:
        assert reloaded["settings"][auto.setting_key] is True
        assert reloaded["settings"][auto.time_key] == auto.default_time
    assert reloaded["lifestyle"]["cuisines"] == ["Pakistani"]


def test_profile_store_rejects_bad_automation_time(tmp_path):
    store = UserProfileStore(tmp_path / "profile.json")
    with pytest.raises(Exception):
        store.update_profile(
            {"settings": {"monthly_budget_template_time": "9am"}}
        )

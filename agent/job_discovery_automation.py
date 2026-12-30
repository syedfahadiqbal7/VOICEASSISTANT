"""Definition of the recurring job-discovery automation (Career Phase 2).

Dependency-light (stdlib only) so ``agent.user_profile`` can import the settings
keys without pulling in network libraries — same pattern as
``agent.email_briefing``. The actual handler lives in
:class:`agent.conversation_manager.ConversationManager` (it runs the discovery
sources, scores against the profile, saves to the encrypted job store and
reports the top matches).

Why discovery, not Excel sync, runs on a schedule: writing the ForJob workbook
is a file write, and file writes are never auto-approved on a schedule. So the
automation only *discovers and saves* (internal encrypted state + read-only API
searches) and notifies the user; syncing to Excel stays a manual, gated action.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class JobDiscoveryAutomation:
    id: str
    setting_key: str          # profile settings bool
    time_key: str             # profile settings HH:MM
    default_time: str
    weekdays: Tuple[int, ...]  # 0 = Monday .. 6 = Sunday
    label: str


# Matches the catalog entry ``job_search_mon_thu`` (weekly, Monday & Thursday).
JOB_DISCOVERY_AUTOMATION = JobDiscoveryAutomation(
    id="job_search_mon_thu",
    setting_key="job_discovery_enabled",
    time_key="job_discovery_time",
    default_time="08:00",
    weekdays=(0, 3),
    label="Job discovery (Mon & Thu)",
)

JOB_DISCOVERY_AUTOMATION_IDS = frozenset({JOB_DISCOVERY_AUTOMATION.id})

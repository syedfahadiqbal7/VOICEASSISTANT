"""Best-effort Windows Firewall rule for the mobile API, for one-step pairing.

Adds a single inbound allow rule for the mobile API port, scoped to the Private
profile and the local subnet, so a phone on the same Wi-Fi/LAN can reach the
desktop. Adding a rule needs administrator rights; when the app is not elevated
this module triggers one UAC prompt. Every failure is non-fatal and reported as
a status string so the pairing UI can guide the user instead of crashing.
"""
from __future__ import annotations

import ctypes
import logging
import subprocess
import sys

logger = logging.getLogger("voiceassistant.mobile_api")

RULE_NAME = "VoiceAssistant Mobile API"

# Status values returned by ensure_firewall_rule().
ADDED = "added"
ALREADY_EXISTS = "already_exists"
NEEDS_ELEVATION = "needs_elevation"
FAILED = "failed"
NOT_WINDOWS = "not_windows"


def _is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _rule_name(port: int) -> str:
    return f"{RULE_NAME} ({port})"


def rule_exists(port: int = 8765) -> bool:
    if sys.platform != "win32":
        return False
    try:
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={_rule_name(port)}"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    # netsh returns 0 when at least one rule matches the name, and non-zero
    # ("No rules match the specified criteria.") when the rule is absent.
    return result.returncode == 0


def _add_args(port: int) -> list[str]:
    return [
        "advfirewall", "firewall", "add", "rule",
        f"name={_rule_name(port)}",
        "dir=in", "action=allow", "protocol=TCP",
        f"localport={port}", "profile=private", "remoteip=LocalSubnet",
    ]


def _add_direct(port: int) -> bool:
    try:
        result = subprocess.run(
            ["netsh", *_add_args(port)],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _add_elevated(port: int) -> bool:
    """Trigger one UAC prompt and add the rule elevated via netsh."""
    arg_list = ",".join(f"'{a}'" for a in _add_args(port))
    ps = (
        "$p = Start-Process -FilePath netsh -ArgumentList "
        f"@({arg_list}) -Verb RunAs -WindowStyle Hidden -PassThru -Wait; "
        "exit $p.ExitCode"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=120, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def ensure_firewall_rule(port: int = 8765, *, allow_elevation: bool = True) -> str:
    """Ensure the inbound allow rule exists. Returns a status constant (non-fatal)."""
    if sys.platform != "win32":
        return NOT_WINDOWS
    if rule_exists(port):
        return ALREADY_EXISTS
    if _is_elevated():
        if _add_direct(port):
            logger.info("Added mobile API firewall rule (elevated)", extra={"event": "mobile.firewall_rule_added"})
            return ADDED
        return FAILED
    if not allow_elevation:
        return NEEDS_ELEVATION
    # One UAC prompt; the user may decline.
    if _add_elevated(port) and rule_exists(port):
        logger.info("Added mobile API firewall rule via UAC", extra={"event": "mobile.firewall_rule_added_uac"})
        return ADDED
    logger.info("Mobile API firewall rule not added (declined or failed)", extra={"event": "mobile.firewall_rule_skipped"})
    return NEEDS_ELEVATION

"""Build short-lived ICE server configuration for signed WebRTC offers.

TURN REST credentials use coturn's shared-secret HMAC-SHA1 mechanism. The
shared secret remains on the desktop; only the expiring username/password
pair is sent to the already authenticated mobile peer inside a signed SDP
offer. Static TURN credentials are deliberately not supported.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import time
from typing import Mapping

_ID = re.compile(r"^[0-9a-f]{32}$")
_ICE_URL = re.compile(r"^(stun|stuns|turn|turns):([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?$", re.IGNORECASE)
_TURN_CREDENTIAL_GRACE_SECONDS = 300
_MAX_SESSION_TTL_SECONDS = 8 * 60 * 60


class IceConfigurationError(ValueError):
    """ICE server configuration is invalid or incomplete."""


def _urls_from_env(value: str, label: str, schemes: set[str]) -> list[str]:
    urls = [part.strip() for part in value.split(",") if part.strip()]
    if len(urls) > 8:
        raise IceConfigurationError(f"{label} may contain at most eight URLs")
    for url in urls:
        match = _ICE_URL.fullmatch(url)
        if not match or match.group(1).lower() not in schemes:
            raise IceConfigurationError(f"{label} contains an unsupported ICE URL")
        port = match.group(3)
        if port is not None and not 1 <= int(port) <= 65535:
            raise IceConfigurationError(f"{label} contains an invalid port")
    return urls


def build_ice_server_config(
    mobile_device_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    now_seconds: int | None = None,
    session_ttl_seconds: int = 4 * 60 * 60,
) -> list[dict[str, object]]:
    """Return a bounded ICE server list with expiring per-device TURN credentials."""
    if not isinstance(mobile_device_id, str) or not _ID.fullmatch(mobile_device_id):
        raise IceConfigurationError("Invalid mobile device identity")
    if (
        type(session_ttl_seconds) is not int
        or not 60 <= session_ttl_seconds <= _MAX_SESSION_TTL_SECONDS
    ):
        raise IceConfigurationError("Invalid active WebRTC session lifetime")
    source = os.environ if environ is None else environ
    stun_urls = _urls_from_env(
        source.get("VOICEASSISTANT_STUN_URLS", ""),
        "VOICEASSISTANT_STUN_URLS",
        {"stun", "stuns"},
    )
    turn_urls = _urls_from_env(
        source.get("VOICEASSISTANT_TURN_URLS", ""),
        "VOICEASSISTANT_TURN_URLS",
        {"turn", "turns"},
    )
    result: list[dict[str, object]] = []
    if stun_urls:
        result.append({"urls": stun_urls})
    if turn_urls:
        secret = source.get("VOICEASSISTANT_TURN_SHARED_SECRET", "")
        if not isinstance(secret, str) or len(secret) < 32:
            raise IceConfigurationError(
                "TURN URLs require VOICEASSISTANT_TURN_SHARED_SECRET (minimum 32 characters)"
            )
        now = int(time.time()) if now_seconds is None else now_seconds
        if type(now) is not int or now < 0:
            raise IceConfigurationError("Invalid ICE credential clock")
        username = f"{now + session_ttl_seconds + _TURN_CREDENTIAL_GRACE_SECONDS}:{mobile_device_id}"
        digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
        credential = base64.b64encode(digest).decode("ascii")
        result.append({
            "urls": turn_urls,
            "username": username,
            "credential": credential,
        })
    if len(result) > 8:
        raise IceConfigurationError("ICE server configuration exceeds its limit")
    return result

"""Short-lived TURN REST credentials for authenticated remote sessions.

Credentials follow coturn's shared-secret REST authentication format. The
shared secret is never returned to clients and must be provisioned out of band.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import time
from urllib.parse import parse_qs, urlsplit


class IceConfigurationError(ValueError):
    """ICE server configuration is missing or unsafe."""


_ALLOWED_SCHEMES = {"stun", "stuns", "turn", "turns"}
_DEVICE_ID = re.compile(r"^[0-9a-f]{32}$")


def _parse_urls(raw: str, *, expected: set[str]) -> list[str]:
    if not isinstance(raw, str):
        raise IceConfigurationError("ICE URL configuration must be text")
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if len(values) > 8:
        raise IceConfigurationError("At most eight ICE URLs may be configured")
    result: list[str] = []
    for value in values:
        try:
            parsed = urlsplit(value)
        except ValueError as error:
            raise IceConfigurationError("ICE URL is malformed") from error
        if parsed.scheme.lower() not in expected or parsed.fragment or parsed.username or parsed.password:
            raise IceConfigurationError("ICE URL has an unsupported scheme or embedded credentials")
        authority = parsed.path.split("?", 1)[0]
        try:
            host_parts = urlsplit("//" + authority)
            hostname = host_parts.hostname
            port = host_parts.port
        except ValueError as error:
            raise IceConfigurationError("ICE URL has an invalid host or port") from error
        if (
            not hostname or host_parts.username or host_parts.password
            or any(char.isspace() for char in hostname)
        ):
            raise IceConfigurationError("ICE URL must contain a valid host and no embedded credentials")
        if parsed.query:
            try:
                query = parse_qs(parsed.query, strict_parsing=True)
            except ValueError as error:
                raise IceConfigurationError("ICE URL query is malformed") from error
            if set(query) != {"transport"} or len(query["transport"]) != 1 or query["transport"][0] not in {"udp", "tcp"}:
                raise IceConfigurationError("ICE URL query may only specify transport=udp or transport=tcp")
        if value not in result:
            result.append(value)
    return result


def build_ice_server_config(
    device_id: str,
    *,
    environ=None,
    now_seconds: int | None = None,
) -> dict:
    """Build public STUN and device-bound, expiring TURN credentials."""
    if not isinstance(device_id, str) or not _DEVICE_ID.fullmatch(device_id):
        raise IceConfigurationError("Invalid authenticated device ID")
    env = os.environ if environ is None else environ
    stun_urls = _parse_urls(
        env.get("VOICEASSISTANT_STUN_URLS", ""),
        expected={"stun", "stuns"},
    )
    turn_urls = _parse_urls(
        env.get("VOICEASSISTANT_TURN_URLS", ""),
        expected={"turn", "turns"},
    )
    if not stun_urls and not turn_urls:
        raise IceConfigurationError("No STUN or TURN servers are configured")

    now = int(time.time()) if now_seconds is None else now_seconds
    if type(now) is not int or now < 0:
        raise IceConfigurationError("Invalid credential clock")

    servers: list[dict] = []
    if stun_urls:
        servers.append({"urls": stun_urls})

    expires_in = 300
    raw_ttl = env.get("VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS", "300")
    try:
        expires_in = int(raw_ttl)
    except (TypeError, ValueError) as error:
        raise IceConfigurationError("TURN credential TTL must be an integer") from error
    if not 60 <= expires_in <= 1800:
        raise IceConfigurationError("TURN credential TTL must be between 60 and 1800 seconds")

    if turn_urls:
        secret = env.get("VOICEASSISTANT_TURN_SHARED_SECRET", "")
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise IceConfigurationError("TURN URLs require a shared secret of at least 32 bytes")
        expiry = now + expires_in
        username = f"{expiry}:{device_id}"
        digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
        credential = base64.b64encode(digest).decode("ascii")
        servers.append({
            "urls": turn_urls,
            "username": username,
            "credential": credential,
            "credentialType": "password",
        })

    return {
        "ice_servers": servers,
        "expires_at_ms": (now + expires_in) * 1000,
        "credential_ttl_seconds": expires_in,
    }

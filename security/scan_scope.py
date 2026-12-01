"""Fail-closed authorization scope checks for application security scans.

This module is a policy gate, not a network sandbox. Scanner workers must still
enforce egress restrictions and pin/validate resolved addresses to prevent DNS
rebinding or access to infrastructure outside the approved engagement.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


class ScopeViolation(ValueError):
    """A requested scan is outside its explicit authorization scope."""


_ACTIVE_SCAN_TYPES = frozenset({"web_active", "api_active", "authenticated_dast"})


def _aware(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ScopeViolation(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _domain(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ScopeViolation("Authorized domain is invalid")
    candidate = value[2:] if value.startswith("*.") else value
    try:
        normalized = candidate.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as error:
        raise ScopeViolation("Authorized domain is invalid") from error
    labels = normalized.split(".")
    if (not normalized or any(not label or len(label) > 63
                              or label.startswith("-") or label.endswith("-")
                              or not all(ch.isalnum() or ch == "-" for ch in label)
                              for label in labels)):
        raise ScopeViolation("Authorized domain is invalid")
    return normalized


@dataclass(frozen=True)
class AuthorizedScanScope:
    """Immutable authorization envelope for one security engagement."""

    workspace_id: str
    engagement_id: str
    authorized_by: str
    authorization_reference: str
    starts_at: datetime
    expires_at: datetime
    allowed_scan_types: tuple[str, ...]
    allowed_domains: tuple[str, ...] = ()
    allowed_networks: tuple[str, ...] = ()
    repository_roots: tuple[str, ...] = ()
    allow_production: bool = False

    def __post_init__(self) -> None:
        # Copy caller collections so the frozen scope cannot be mutated indirectly.
        for field_name in ("allowed_scan_types", "allowed_domains", "allowed_networks", "repository_roots"):
            value = getattr(self, field_name)
            if isinstance(value, (str, bytes)):
                raise ScopeViolation(f"{field_name} must be a collection of strings")
            try:
                object.__setattr__(self, field_name, tuple(value))
            except TypeError as error:
                raise ScopeViolation(f"{field_name} must be a collection of strings") from error
        if not isinstance(self.allow_production, bool):
            raise ScopeViolation("allow_production must be a boolean")

        for field_name in ("workspace_id", "engagement_id", "authorized_by", "authorization_reference"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ScopeViolation(f"{field_name} is required and must be bounded")
        starts = _aware(self.starts_at, "starts_at")
        expires = _aware(self.expires_at, "expires_at")
        if expires <= starts:
            raise ScopeViolation("expires_at must be later than starts_at")
        if not self.allowed_scan_types or any(
            not isinstance(item, str) or not item.strip() or len(item) > 64
            for item in self.allowed_scan_types
        ):
            raise ScopeViolation("At least one valid scan type must be authorized")
        for domain in self.allowed_domains:
            _domain(domain)
        for network in self.allowed_networks:
            if not isinstance(network, str) or not network.strip():
                raise ScopeViolation("Authorized IP network is invalid")
            try:
                ipaddress.ip_network(network, strict=False)
            except (TypeError, ValueError) as error:
                raise ScopeViolation("Authorized IP network is invalid") from error
        for root in self.repository_roots:
            if not isinstance(root, str) or not root.strip() or len(root) > 2048:
                raise ScopeViolation("Repository root is invalid")


def _scope_is_active(scope: AuthorizedScanScope, now: datetime | None) -> None:
    current = _aware(now or datetime.now(timezone.utc), "now")
    if current < _aware(scope.starts_at, "starts_at") or current >= _aware(scope.expires_at, "expires_at"):
        raise ScopeViolation("Authorization scope is not currently active")


def validate_network_target(
    scope: AuthorizedScanScope,
    target: str,
    scan_type: str,
    *,
    now: datetime | None = None,
    is_production: bool = False,
) -> str:
    """Validate an explicit URL, hostname, or IP against an active engagement."""
    _scope_is_active(scope, now)
    if not isinstance(scan_type, str) or scan_type not in scope.allowed_scan_types:
        raise ScopeViolation("Scan type is not authorized for this engagement")
    if not isinstance(is_production, bool):
        raise ScopeViolation("Production classification must be a boolean")
    if is_production and not scope.allow_production:
        raise ScopeViolation("Production scanning is not authorized")

    if not isinstance(target, str) or not target.strip() or len(target) > 4096:
        raise ScopeViolation("Scan target is invalid")
    raw = target.strip()
    has_scheme = "://" in raw
    candidate = raw if has_scheme else "//" + raw
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ScopeViolation("Scan target URL is malformed") from error
    if not host or parsed.username is not None or parsed.password is not None:
        raise ScopeViolation("Scan target must not contain credentials and must include a host")
    if "*" in host:
        raise ScopeViolation("Wildcard hosts are not valid scan targets")
    if has_scheme and parsed.scheme.lower() not in {"http", "https"}:
        raise ScopeViolation("Only HTTP and HTTPS targets are supported")
    if parsed.fragment:
        raise ScopeViolation("URL fragments are not valid scan targets")
    if port is not None and not 1 <= port <= 65535:
        raise ScopeViolation("Target port is invalid")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        normalized_host = _domain(host)
        allowed = False
        for item in scope.allowed_domains:
            wildcard = item.startswith("*.")
            authorized = _domain(item)
            if (wildcard and normalized_host.endswith("." + authorized)) or (
                not wildcard and normalized_host == authorized
            ):
                allowed = True
                break
        if not allowed:
            raise ScopeViolation("Target hostname is outside the authorized domain list")
    else:
        allowed = any(address in ipaddress.ip_network(item, strict=False) for item in scope.allowed_networks)
        if not allowed:
            raise ScopeViolation("Target IP is outside the authorized network list")

    if has_scheme:
        return raw
    return host if port is None else f"{host}:{port}"


def validate_repository_target(
    scope: AuthorizedScanScope,
    target_path: str,
    scan_type: str,
    *,
    now: datetime | None = None,
) -> Path:
    """Resolve a repository path and ensure it remains under an approved root."""
    _scope_is_active(scope, now)
    if not isinstance(scan_type, str) or scan_type not in scope.allowed_scan_types:
        raise ScopeViolation("Scan type is not authorized for this engagement")
    if not isinstance(target_path, str) or not target_path.strip() or len(target_path) > 4096:
        raise ScopeViolation("Repository target is invalid")
    try:
        candidate = Path(target_path).expanduser().resolve(strict=True)
        if not candidate.is_dir():
            raise ScopeViolation("Repository target must be an existing directory")
        roots = [Path(root).expanduser().resolve(strict=True) for root in scope.repository_roots]
        if any(not root.is_dir() for root in roots):
            raise ScopeViolation("Every authorized repository root must be an existing directory")
    except OSError as error:
        raise ScopeViolation("Repository target or authorized root is unavailable") from error
    if not any(candidate == root or root in candidate.parents for root in roots):
        raise ScopeViolation("Repository target is outside the authorized roots")
    return candidate

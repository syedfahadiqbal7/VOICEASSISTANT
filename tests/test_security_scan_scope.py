from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from security.scan_scope import (
    AuthorizedScanScope,
    ScopeViolation,
    validate_network_target,
    validate_repository_target,
)


NOW = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def scope(tmp_path=None, **overrides):
    values = {
        "workspace_id": "internal-security",
        "engagement_id": "eng-2026-001",
        "authorized_by": "security-owner",
        "authorization_reference": "CHANGE-12345",
        "starts_at": NOW - timedelta(hours=1),
        "expires_at": NOW + timedelta(hours=4),
        "allowed_scan_types": ("web_passive", "web_active", "static_code"),
        "allowed_domains": ("example.com", "*.staging.example.net"),
        "allowed_networks": ("10.20.0.0/16", "2001:db8:abcd::/48"),
        "repository_roots": (str(tmp_path),) if tmp_path else (),
        "allow_production": False,
    }
    values.update(overrides)
    return AuthorizedScanScope(**values)


def test_exact_domain_and_explicit_wildcard_are_allowed():
    policy = scope()
    assert validate_network_target(policy, "https://example.com/login", "web_passive", now=NOW) == "https://example.com/login"
    assert validate_network_target(policy, "api.staging.example.net:8443", "web_active", now=NOW) == "api.staging.example.net:8443"


@pytest.mark.parametrize("target", [
    "https://example.com.attacker.invalid",
    "https://attacker-example.com",
    "https://staging.example.net",
    "https://user:pass@example.com",
    "ftp://example.com",
    "https://example.com/#fragment",
])
def test_rejects_lookalike_or_unsafe_urls(target):
    with pytest.raises(ScopeViolation):
        validate_network_target(scope(), target, "web_passive", now=NOW)


def test_ip_targets_must_be_inside_explicit_cidr():
    policy = scope()
    assert validate_network_target(policy, "10.20.5.7", "web_passive", now=NOW) == "10.20.5.7"
    assert validate_network_target(policy, "https://[2001:db8:abcd::5]/health", "web_passive", now=NOW)
    with pytest.raises(ScopeViolation):
        validate_network_target(policy, "192.168.1.10", "web_passive", now=NOW)


def test_scope_expiry_and_start_time_fail_closed():
    policy = scope()
    with pytest.raises(ScopeViolation, match="not currently active"):
        validate_network_target(policy, "example.com", "web_passive", now=policy.expires_at)
    with pytest.raises(ScopeViolation, match="not currently active"):
        validate_network_target(policy, "example.com", "web_passive", now=policy.starts_at - timedelta(seconds=1))


def test_unauthorized_scan_type_and_production_target_are_rejected():
    policy = scope()
    with pytest.raises(ScopeViolation, match="not authorized"):
        validate_network_target(policy, "example.com", "api_active", now=NOW)
    with pytest.raises(ScopeViolation, match="Production"):
        validate_network_target(policy, "example.com", "web_active", now=NOW, is_production=True)


def test_naive_datetime_is_rejected():
    with pytest.raises(ScopeViolation, match="timezone-aware"):
        scope(starts_at=datetime(2026, 12, 1, 9, 0))


def test_repository_scan_is_confined_to_resolved_authorized_root(tmp_path):
    root = tmp_path / "repo"
    nested = root / "src"
    outside = tmp_path / "other"
    nested.mkdir(parents=True)
    outside.mkdir()
    policy = scope(tmp_path=root)
    assert validate_repository_target(policy, str(nested), "static_code", now=NOW) == nested.resolve()
    with pytest.raises(ScopeViolation, match="outside"):
        validate_repository_target(policy, str(outside), "static_code", now=NOW)


def test_repository_symlink_cannot_escape_authorized_root(tmp_path):
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    link = root / "external"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this platform")
    policy = scope(tmp_path=root)
    with pytest.raises(ScopeViolation, match="outside"):
        validate_repository_target(policy, str(link), "static_code", now=NOW)


def test_authorization_metadata_and_scan_types_are_mandatory():
    with pytest.raises(ScopeViolation):
        scope(authorization_reference="")
    with pytest.raises(ScopeViolation):
        scope(allowed_scan_types=())



def test_wildcard_authorization_does_not_allow_apex_or_wildcard_target():
    policy = scope()
    with pytest.raises(ScopeViolation):
        validate_network_target(policy, "staging.example.net", "web_active", now=NOW)
    with pytest.raises(ScopeViolation):
        validate_network_target(policy, "*.api.staging.example.net", "web_active", now=NOW)
    assert validate_network_target(
        policy, "api.staging.example.net", "web_active", now=NOW
    ) == "api.staging.example.net"


def test_scope_copies_mutable_collections_and_rejects_invalid_production_flag():
    scan_types = ["static_code"]
    domains = ["example.com"]
    policy = scope(allowed_scan_types=scan_types, allowed_domains=domains)
    scan_types.append("web_active")
    domains.append("attacker.invalid")
    assert policy.allowed_scan_types == ("static_code",)
    assert policy.allowed_domains == ("example.com",)
    with pytest.raises((AttributeError, TypeError)):
        policy.allowed_domains += ("attacker.invalid",)
    with pytest.raises(ScopeViolation, match="boolean"):
        scope(allow_production="false")


def test_repository_validator_rejects_non_string_scan_type(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    policy = scope(tmp_path=root)
    with pytest.raises(ScopeViolation, match="Scan type"):
        validate_repository_target(policy, str(root), [], now=NOW)


def test_authorized_repository_roots_must_be_directories(tmp_path):
    root_file = tmp_path / "not-a-directory.txt"
    root_file.write_text("x", encoding="utf-8")
    policy = scope(repository_roots=(str(root_file),))
    candidate = tmp_path / "child"
    candidate.mkdir()
    with pytest.raises(ScopeViolation, match="directory"):
        validate_repository_target(policy, str(candidate), "static_code", now=NOW)


@pytest.mark.parametrize("network", [None, 123, ["10.0.0.0/8"], ""])
def test_invalid_authorized_network_types_fail_with_scope_violation(network):
    with pytest.raises(ScopeViolation, match="Authorized IP network"):
        scope(allowed_networks=(network,))


@pytest.mark.parametrize("production_flag", ["false", 1, None, []])
def test_production_classification_must_be_an_explicit_boolean(production_flag):
    with pytest.raises(ScopeViolation, match="classification"):
        validate_network_target(
            scope(), "example.com", "web_passive", now=NOW,
            is_production=production_flag,
        )

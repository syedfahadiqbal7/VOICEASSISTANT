# Security Workspace — Authorized Scan Scope Foundation

This document describes the first implementation slice for the on-premises
Application Security & Compliance workspace.

## Implemented in this slice

- Immutable engagement scope with workspace and engagement identifiers.
- Required authorizer and authorization evidence reference.
- Time-bounded authorization using timezone-aware UTC instants.
- Explicit allowed scan-type list.
- Exact domain and explicitly declared wildcard subdomain matching.
- Explicit IPv4/IPv6 CIDR matching.
- Repository directory confinement after symlink resolution.
- Production targets rejected unless production authorization is explicitly recorded.
- Fail-closed exceptions for malformed, expired, unapproved or out-of-scope targets.

## Security boundary and limitations

The scan scope module is a policy validation layer. It does not execute scanners,
persist authorization records, prove that the authorizer has authority, or enforce
network egress. A scanner worker must separately enforce DNS resolution pinning,
redirect re-validation, outbound network restrictions, process/resource limits,
secret redaction and artifact isolation. A future UI/API must collect and retain
the signed approval/change evidence before constructing this scope.

No active scanner is invoked by this module. No production or third-party target
is authorized implicitly. The default policy denies production scanning.

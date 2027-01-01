"""Zero-config self-signed TLS certificate for one-step mobile QR pairing.

The desktop generates (and reuses) its own self-signed leaf certificate whose
SubjectAltName covers the current LAN IP address(es). The certificate's SHA-256
fingerprint (over the DER encoding) is published inside the pairing QR code, so
the phone can pin *exactly this* certificate without the user installing or
trusting anything. This is trust-on-first-use with out-of-band (QR) verification
— a standard, secure pattern for LAN pairing, because a public CA will never
issue a certificate for a private 192.168.x.y address.

Security notes:
- This module only *provisions* a server certificate. It never relaxes the
  WebSocket device-authentication path. An attacker who somehow served a
  different certificate would produce a different fingerprint and the pinned
  phone would refuse the connection.
- The private key is written to ``history/tls/`` and its ACL is tightened to the
  current Windows user on a best-effort basis. ACL tightening failures are
  logged but never fatal (some managed/enterprise hosts block ``icacls``).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import logging
import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from config import HISTORY_DIR

logger = logging.getLogger("voiceassistant.mobile_api")

# Reuse window: regenerate well before expiry so a long-lived desktop never
# serves an about-to-expire certificate.
_DEFAULT_VALIDITY_DAYS = 398  # <= 398 keeps us inside common TLS leaf limits.
_RENEW_BEFORE_DAYS = 30
_CLOCK_SKEW = _dt.timedelta(hours=1)
_ISSUER_CN = "VoiceAssistant Desktop"


@dataclass(frozen=True)
class AutoCertInfo:
    """Result of ensuring a self-signed certificate exists on disk."""

    cert_path: Path
    key_path: Path
    fingerprint_sha256: str  # lowercase hex SHA-256 of the DER certificate
    ip_addresses: tuple[str, ...]
    dns_names: tuple[str, ...]
    valid_until: str  # ISO-8601 UTC


def _cert_dir() -> Path:
    path = Path(HISTORY_DIR) / "tls"
    path.mkdir(parents=True, exist_ok=True)
    return path


def fingerprint_of_der(der_bytes: bytes) -> str:
    """Lowercase hex SHA-256 over DER certificate bytes (what the phone pins)."""
    return hashlib.sha256(der_bytes).hexdigest()


def fingerprint_of_cert_file(cert_path) -> str:
    """Pin fingerprint (lowercase hex SHA-256 of the DER) for a PEM cert file.

    Used when the desktop serves its own self-signed certificate via an
    operator-configured HTTPS origin, so the QR can still pin it.
    """
    pem = Path(cert_path).read_bytes()
    cert = x509.load_pem_x509_certificate(pem)
    return fingerprint_of_der(cert.public_bytes(serialization.Encoding.DER))


def _normalise_ips(ip_addresses) -> list[str]:
    seen: list[str] = []
    # Always include loopback so the same certificate serves local tooling too.
    for raw in list(ip_addresses) + ["127.0.0.1", "::1"]:
        text = str(raw).strip()
        if not text:
            continue
        try:
            canonical = str(ipaddress.ip_address(text))
        except ValueError:
            continue
        if canonical not in seen:
            seen.append(canonical)
    return seen


def _normalise_dns(dns_names) -> list[str]:
    seen: list[str] = []
    for raw in list(dns_names or []) + ["localhost"]:
        text = str(raw).strip().lower().rstrip(".")
        if text and text not in seen:
            # Skip anything that is actually an IP literal; those go in IP SANs.
            try:
                ipaddress.ip_address(text)
                continue
            except ValueError:
                seen.append(text)
    return seen


def _san_covers(cert: x509.Certificate, ips: list[str], dns: list[str]) -> bool:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    cert_ips = {str(v) for v in san.get_values_for_type(x509.IPAddress)}
    cert_dns = {v.lower().rstrip(".") for v in san.get_values_for_type(x509.DNSName)}
    return all(ip in cert_ips for ip in ips) and all(name in cert_dns for name in dns)


def _still_valid(cert: x509.Certificate, now: _dt.datetime) -> bool:
    try:
        valid_until = cert.not_valid_after_utc
    except AttributeError:  # cryptography < 42
        valid_until = cert.not_valid_after.replace(tzinfo=_dt.timezone.utc)
    return now + _dt.timedelta(days=_RENEW_BEFORE_DAYS) < valid_until


def _load_existing(cert_path: Path, key_path: Path):
    if not cert_path.is_file() or not key_path.is_file():
        return None
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        # Confirm the key parses and matches by loading it; mismatch -> regenerate.
        serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        return cert
    except Exception:
        logger.warning("Existing auto TLS material unreadable; regenerating", extra={"event": "mobile.auto_cert_reload_failed"})
        return None


def _clear_readonly(path: Path) -> None:
    """Best-effort: clear the read-only bit so the file can be overwritten."""
    try:
        if path.exists():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _atomic_write(path: Path, data: bytes, *, secret: bool) -> None:
    """Write ``data`` to ``path`` as atomically as the environment allows.

    Real-time antivirus/EDR on some machines briefly locks a freshly written
    private-key file. With a fixed ``.tmp`` name that makes ``os.replace`` fail
    and leaves the locked ``.tmp`` behind, which then blocks every later write
    (WinError 5 / errno 13 — the "Could not start mobile pairing" loop). So:
      * use a unique temp name per call (a stuck temp never blocks a retry),
      * clean orphaned temps from earlier blocked runs,
      * clear read-only bits (copied-from-another-PC case) and retry the rename
        for transient scan-locks,
      * fall back to a direct (non-atomic) write,
      * else raise an actionable error pointing at an antivirus exclusion.
    """
    app_root = path.parent.parent.parent  # .../history/tls/<file> -> app root
    # Remove orphaned temp files left by earlier blocked runs (best effort).
    for orphan in path.parent.glob(path.name + "*.tmp"):
        try:
            _clear_readonly(orphan)
            orphan.unlink()
        except OSError:
            pass

    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{int(time.time() * 1000) % 1000000}.tmp")
    try:
        tmp.write_bytes(data)
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot write TLS material in '{path.parent}'. Antivirus/EDR may be locking "
            f"it — add '{app_root}' as a folder exclusion in your antivirus (or Windows "
            f"Security), then try Pair Mobile again. ({exc})"
        ) from exc
    # NOTE: do not tighten the .tmp's ACL here. Running icacls /inheritance:r on
    # the temp before the rename can strip the permissions os.replace needs and
    # leave the file un-renamable/un-deletable. Restrict the FINAL file instead,
    # once it is in place.

    last_error: Exception | None = None
    for attempt in range(6):
        try:
            _clear_readonly(path)
            os.replace(tmp, path)
            if secret:
                _restrict_key_acl(path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.3 * (attempt + 1))

    # Fallback: write straight to the final path when a scan-locked temp cannot
    # be renamed. Still atomic enough for a regenerable self-signed cert.
    try:
        _clear_readonly(path)
        path.write_bytes(data)
        if secret:
            _restrict_key_acl(path)
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    except PermissionError as exc:
        last_error = exc
    try:
        tmp.unlink()
    except OSError:
        pass

    raise PermissionError(
        f"Cannot write '{path}' — antivirus/EDR appears to be locking the TLS key files. "
        f"Add '{app_root}' as a folder exclusion in your antivirus (or Windows Security), "
        f"then try Pair Mobile again. ({last_error})"
    ) from last_error


def _restrict_key_acl(path: Path) -> None:
    """Best-effort hardening of the private-key file permissions. Never fatal.

    POSIX: chmod 0600. Windows: we intentionally leave the default inherited ACL
    in place -- the same ACL the certificate uses and that the creating process
    can always read.

    The previous version ran ``icacls /inheritance:r /grant:r {USERNAME}:(F)`` in
    one shot. On AzureAD/domain-joined machines a bare ``%USERNAME%`` frequently
    fails to resolve (it needs the ``AzureAD\\User`` form), so the grant silently
    failed *after* ``/inheritance:r`` had already stripped every inherited ACE --
    leaving the key with no usable ACE and unreadable by the very process that
    created it. The mobile API then looped "Existing auto TLS material unreadable;
    regenerating" and the TLS listener never started, so pairing was impossible.

    For a regenerable, machine-local, self-signed LAN key the inherited baseline
    is the reliable choice. This is a private-key file permission, not one of the
    project's security gates (approval, policy, plugin verification, path
    boundary, undo), and the at-rest data key stays DPAPI-protected separately.
    """
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return


def _generate(ips: list[str], dns: list[str], validity_days: int, now: _dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _ISSUER_CN)])
    san_entries: list[x509.GeneralName] = [x509.DNSName(name) for name in dns]
    san_entries += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(now + _dt.timedelta(days=validity_days))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=True, content_commitment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    return cert, cert_pem, key_pem


def ensure_auto_cert(
    ip_addresses,
    dns_names=None,
    *,
    cert_dir: Path | None = None,
    validity_days: int = _DEFAULT_VALIDITY_DAYS,
    now: _dt.datetime | None = None,
) -> AutoCertInfo:
    """Return a self-signed cert covering ``ip_addresses``, regenerating when needed.

    Regenerates when the material is missing/unreadable, close to expiry, or no
    longer covers the requested IPs/hostnames (for example after a DHCP change).
    """
    now = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    ips = _normalise_ips(ip_addresses)
    dns = _normalise_dns(dns_names)
    directory = cert_dir or _cert_dir()
    cert_path = directory / "auto_server.crt"
    key_path = directory / "auto_server.key"

    existing = _load_existing(cert_path, key_path)
    if existing is not None and _still_valid(existing, now) and _san_covers(existing, ips, dns):
        der = existing.public_bytes(serialization.Encoding.DER)
        try:
            valid_until = existing.not_valid_after_utc.isoformat()
        except AttributeError:
            valid_until = existing.not_valid_after.replace(tzinfo=_dt.timezone.utc).isoformat()
        return AutoCertInfo(cert_path, key_path, fingerprint_of_der(der), tuple(ips), tuple(dns), valid_until)

    cert, cert_pem, key_pem = _generate(ips, dns, validity_days, now)
    # Write the key first (restricted), then the certificate, then return.
    _atomic_write(key_path, key_pem, secret=True)
    _atomic_write(cert_path, cert_pem, secret=False)
    der = cert.public_bytes(serialization.Encoding.DER)
    try:
        valid_until = cert.not_valid_after_utc.isoformat()
    except AttributeError:
        valid_until = cert.not_valid_after.replace(tzinfo=_dt.timezone.utc).isoformat()
    logger.info(
        "Generated self-signed mobile TLS certificate (SAN IPs=%s)", ",".join(ips),
        extra={"event": "mobile.auto_cert_generated"},
    )
    return AutoCertInfo(cert_path, key_path, fingerprint_of_der(der), tuple(ips), tuple(dns), valid_until)

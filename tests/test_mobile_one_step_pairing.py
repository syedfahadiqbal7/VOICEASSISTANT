"""One-step QR pairing: auto self-signed cert, LAN detect, QR fingerprint pin,
and the security invariants that binding to the LAN must preserve."""
import base64
import hashlib
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mobile_api import auto_cert, lan_detect, server
from mobile_api.pairing import PairingCoordinator, PairingError
from mobile_api.tls_config import validate_tls_certificate


# --------------------------- auto_cert ---------------------------------------

def _der_fp(cert_path: Path) -> str:
    der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def test_auto_cert_generates_reuses_and_regenerates(tmp_path):
    a = auto_cert.ensure_auto_cert(["192.168.1.118"], cert_dir=tmp_path)
    assert a.cert_path.is_file() and a.key_path.is_file()
    assert a.fingerprint_sha256 == _der_fp(a.cert_path)
    assert "192.168.1.118" in a.ip_addresses and "127.0.0.1" in a.ip_addresses

    # Same inputs -> reuse, identical fingerprint (no regeneration).
    b = auto_cert.ensure_auto_cert(["192.168.1.118"], cert_dir=tmp_path)
    assert b.fingerprint_sha256 == a.fingerprint_sha256

    # Different IP (e.g. DHCP change) -> regenerate with a new fingerprint.
    c = auto_cert.ensure_auto_cert(["10.0.0.5"], cert_dir=tmp_path)
    assert c.fingerprint_sha256 != a.fingerprint_sha256
    assert "10.0.0.5" in c.ip_addresses


def test_auto_cert_passes_existing_tls_validation(tmp_path):
    info = auto_cert.ensure_auto_cert(["192.168.1.50"], cert_dir=tmp_path)
    meta = validate_tls_certificate(info.cert_path, info.key_path, public_url="https://192.168.1.50:8765")
    assert meta["renewal_warning"] is False
    # Loopback is always covered so local tooling keeps working.
    validate_tls_certificate(info.cert_path, info.key_path, public_url="https://127.0.0.1:8765")


# --------------------------- lan_detect --------------------------------------

@pytest.mark.parametrize("ip,ok", [
    ("192.168.1.10", True),
    ("10.1.2.3", True),
    ("172.16.5.6", True),
    ("127.0.0.1", False),      # loopback
    ("169.254.1.2", False),    # link-local / APIPA
    ("8.8.8.8", False),        # public
    ("not-an-ip", False),
])
def test_private_v4_classification(ip, ok):
    assert lan_detect._is_usable_private_v4(ip) is ok


def test_all_lan_ipv4_orders_primary_first_virtual_last(monkeypatch):
    monkeypatch.setattr(lan_detect, "primary_lan_ipv4", lambda: "192.168.1.118")
    monkeypatch.setattr(lan_detect, "_enumerate_with_psutil", lambda: [
        ("172.17.128.1", True),    # WSL virtual
        ("192.168.0.91", False),   # real Ethernet
        ("192.168.1.118", False),  # real Wi-Fi (primary)
    ])
    ordered = lan_detect.all_lan_ipv4()
    assert ordered[0] == "192.168.1.118"          # primary first
    assert ordered[-1] == "172.17.128.1"          # virtual last
    assert ordered.index("192.168.0.91") < ordered.index("172.17.128.1")


# --------------------------- QR fingerprint in pairing -----------------------

class _FakeRegistry:
    def revoke(self, *a, **k):
        pass


def _desktop_identity():
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pub = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return {
        "identity_id": "0" * 32,
        "algorithm": "Ed25519",
        "public_key": pub,
        "fingerprint_sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_qr_includes_cert_fingerprint_when_provided():
    pc = PairingCoordinator(_FakeRegistry())
    fp = "a" * 64
    payload = pc.create_session("https://192.168.1.118:8765", desktop_identity=_desktop_identity(), tls_cert_fingerprint=fp)
    assert payload["tls_cert_fingerprint"] == fp


def test_qr_omits_cert_fingerprint_when_absent():
    pc = PairingCoordinator(_FakeRegistry())
    payload = pc.create_session("https://192.168.1.118:8765", desktop_identity=_desktop_identity())
    assert "tls_cert_fingerprint" not in payload


@pytest.mark.parametrize("bad", ["xyz", "a" * 63, "a" * 65, 123, "g" * 64])
def test_qr_rejects_invalid_cert_fingerprint(bad):
    pc = PairingCoordinator(_FakeRegistry())
    with pytest.raises(PairingError):
        pc.create_session("https://192.168.1.118:8765", desktop_identity=_desktop_identity(), tls_cert_fingerprint=bad)


def test_qr_cert_fingerprint_uppercase_is_normalised():
    """Uppercase hex is valid and normalised to lowercase (desktop emits lowercase)."""
    pc = PairingCoordinator(_FakeRegistry())
    payload = pc.create_session(
        "https://192.168.1.118:8765", desktop_identity=_desktop_identity(), tls_cert_fingerprint="A" * 64
    )
    assert payload["tls_cert_fingerprint"] == "a" * 64


# --------------------------- bind-gate + security invariant ------------------

def test_non_loopback_bind_gate(monkeypatch):
    monkeypatch.setattr(server.mobile_devices, "is_configured", lambda: False)
    # Loopback is always allowed regardless of auth.
    assert server._non_loopback_bind_refused("127.0.0.1", "", False) is False
    # LAN with no device, no token, no TLS -> refused (unchanged behaviour).
    assert server._non_loopback_bind_refused("0.0.0.0", "", False) is True
    # LAN with TLS served (auto-cert pairing) -> allowed.
    assert server._non_loopback_bind_refused("0.0.0.0", "", True) is False
    # LAN with a long shared token -> allowed even without TLS.
    assert server._non_loopback_bind_refused("0.0.0.0", "x" * 32, False) is False
    # A device registry configured -> allowed.
    monkeypatch.setattr(server.mobile_devices, "is_configured", lambda: True)
    assert server._non_loopback_bind_refused("0.0.0.0", "", False) is False


def test_unauthenticated_non_loopback_client_is_rejected(monkeypatch):
    """SECURITY INVARIANT: enabling TLS + LAN bind must NOT grant a free principal
    to an unauthenticated, non-loopback client. Only a loopback listener does."""
    monkeypatch.setenv("VOICEASSISTANT_MOBILE_HOST", "0.0.0.0")
    monkeypatch.delenv("VOICEASSISTANT_MOBILE_TOKEN", raising=False)
    monkeypatch.setattr(server.mobile_devices, "is_configured", lambda: False)
    # No credentials at all -> no principal (the /ws endpoint then closes with 1008).
    assert server._mobile_principal({}) is None

    # Sanity: a loopback listener still grants the local convenience principal.
    monkeypatch.setenv("VOICEASSISTANT_MOBILE_HOST", "127.0.0.1")
    principal = server._mobile_principal({})
    assert principal is not None and principal.get("role") == "operator"

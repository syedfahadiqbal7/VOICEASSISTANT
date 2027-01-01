"""Detect the desktop's LAN IPv4 address(es) for one-step mobile pairing.

``primary_lan_ipv4`` returns the source address of the machine's default route
(the interface that actually reaches off-box), which is normally the address a
phone on the same network uses to reach the desktop. ``all_lan_ipv4`` enumerates
every private IPv4 so the auto certificate can cover each network the desktop is
attached to (useful when the host has both Wi-Fi and Ethernet on different
subnets). Virtual adapters (WSL, Hyper-V, VMware, loopback) are ordered last.
"""
from __future__ import annotations

import ipaddress
import logging
import socket

logger = logging.getLogger("voiceassistant.mobile_api")

# Interface-name fragments that indicate a virtual / non-LAN adapter.
_VIRTUAL_HINTS = (
    "wsl", "hyper-v", "hyperv", "vethernet", "virtual", "loopback",
    "vmware", "vbox", "virtualbox", "bluetooth", "docker", "tailscale", "zerotier",
)


def _is_usable_private_v4(text: str) -> bool:
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    return (
        addr.version == 4
        and addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local  # 169.254.x.y (APIPA / no DHCP)
        and not addr.is_unspecified
    )


def primary_lan_ipv4() -> str | None:
    """Source IP of the default route, via a UDP socket that sends no packets."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # 192.0.2.1 is TEST-NET-1 (RFC 5737); connecting a UDP socket only makes
        # the OS choose an egress interface — nothing is actually sent.
        sock.connect(("192.0.2.1", 9))
        candidate = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    return candidate if _is_usable_private_v4(candidate) else None


def _enumerate_with_psutil() -> list[tuple[str, bool]]:
    """Return (ip, is_virtual) pairs using psutil when available."""
    import psutil  # Imported lazily so the module loads even if psutil is absent.

    results: list[tuple[str, bool]] = []
    for name, addrs in psutil.net_if_addrs().items():
        is_virtual = any(hint in name.lower() for hint in _VIRTUAL_HINTS)
        for addr in addrs:
            if addr.family == socket.AF_INET and _is_usable_private_v4(addr.address):
                results.append((addr.address, is_virtual))
    return results


def _enumerate_fallback() -> list[tuple[str, bool]]:
    """Best-effort enumeration without psutil (cannot flag virtual adapters)."""
    found: list[tuple[str, bool]] = []
    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        ips = []
    for ip in ips:
        if _is_usable_private_v4(ip):
            found.append((ip, False))
    return found


def all_lan_ipv4() -> list[str]:
    """All private IPv4 addresses, primary first and virtual adapters last."""
    primary = primary_lan_ipv4()
    try:
        pairs = _enumerate_with_psutil()
    except Exception:  # psutil missing or failed — degrade gracefully.
        pairs = _enumerate_fallback()

    # Deduplicate while preserving (is_virtual) classification.
    virtual_flag: dict[str, bool] = {}
    for ip, is_virtual in pairs:
        virtual_flag[ip] = virtual_flag.get(ip, True) and is_virtual
    if primary and primary not in virtual_flag:
        virtual_flag[primary] = False

    def sort_key(ip: str):
        return (
            0 if ip == primary else 1,          # default-route IP first
            1 if virtual_flag.get(ip) else 0,   # real adapters before virtual
            ip,
        )

    return sorted(virtual_flag, key=sort_key)

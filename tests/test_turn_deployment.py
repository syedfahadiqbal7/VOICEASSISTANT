from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def _deployment():
    return yaml.safe_load((ROOT / "docker-compose.turn.yml").read_text(encoding="utf-8"))


def test_coturn_compose_uses_pinned_image_and_required_secret():
    service = _deployment()["services"]["coturn"]
    assert service["image"] == "coturn/coturn:4.6.3"
    command = service["command"]
    assert "--use-auth-secret" in command
    assert any("--static-auth-secret=${VOICEASSISTANT_TURN_SHARED_SECRET:?" in item for item in command)
    assert any("--external-ip=${VOICEASSISTANT_TURN_EXTERNAL_IP:?" in item for item in command)
    assert any("--cert=/etc/coturn/tls/fullchain.pem" == item for item in command)
    assert any("--pkey=/etc/coturn/tls/privkey.pem" == item for item in command)


def test_coturn_exposes_signaling_and_bounded_relay_ports():
    service = _deployment()["services"]["coturn"]
    assert set(service["ports"]) == {
        "3478:3478/udp",
        "3478:3478/tcp",
        "5349:5349/tcp",
        "5349:5349/udp",
        "49160-49200:49160-49200/udp",
        "49160-49200:49160-49200/tcp",
    }
    command = service["command"]
    assert "--min-port=49160" in command
    assert "--max-port=49200" in command


def test_coturn_container_has_hardening_and_read_only_certificate_mount():
    service = _deployment()["services"]["coturn"]
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert "--no-cli" in service["command"]
    assert "--no-loopback-peers" in service["command"]
    assert "--no-multicast-peers" in service["command"]
    assert any(item.endswith(":/etc/coturn/tls:ro") for item in service["volumes"])


def test_example_turn_environment_has_no_live_secret_or_real_host():
    sample = (ROOT / ".env.turn.example").read_text(encoding="utf-8")
    assert "replace-with-at-least-32-random-bytes" in sample
    assert "203.0.113.10" in sample
    assert "-----BEGIN" not in sample

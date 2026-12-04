from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1] / "deploy" / "coturn"


def test_compose_requires_digest_pinned_image_and_hardened_runtime():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "COTURN_IMAGE:?" in compose
    assert "network_mode: host" in compose
    assert "read_only: true" in compose
    assert "no-new-privileges:true" in compose
    assert "cap_drop:" in compose and "- ALL" in compose
    assert "pids_limit:" in compose
    assert "mem_limit:" in compose
    assert "secrets/turnserver.conf" in compose
    assert "3478" not in compose  # host networking: listeners are configured in coturn


def test_example_turn_config_requires_rest_auth_tls_and_bounded_relay_ports():
    config = (ROOT / "turnserver.conf.example").read_text(encoding="utf-8")
    required = (
        "fingerprint",
        "use-auth-secret",
        "static-auth-secret=REPLACE_WITH_64_HEX_CHAR_RANDOM_SECRET",
        "tls-listening-port=5349",
        "cert=/certs/fullchain.pem",
        "pkey=/certs/privkey.pem",
        "no-cli",
        "no-loopback-peers",
        "no-multicast-peers",
        "no-tlsv1",
        "no-tlsv1_1",
        "min-port=49160",
        "max-port=49200",
    )
    for directive in required:
        assert directive in config
    assert "lt-cred-mech" not in config
    assert "static-auth-secret=REPLACE_WITH_64_HEX_CHAR_RANDOM_SECRET" in config
    assert len(re.findall(r"^denied-peer-ip=", config, re.MULTILINE)) >= 7


def test_deployment_gitignores_local_secrets_and_private_certificates():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for entry in (".env", "secrets/", "certs/", "*.pem", "*.key"):
        assert entry in ignored


def test_image_example_is_explicitly_non_deployable_until_digest_is_verified():
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^COTURN_IMAGE=coturn/coturn@sha256:REPLACE_WITH_VERIFIED_64_HEX_DIGEST$", env_example, re.MULTILINE)

"""Docker-isolated, offline Semgrep, Gitleaks and Trivy adapters.

Containers have no network, no capabilities, a read-only filesystem and source/
rules/cache mounts only. Images must be preloaded and pinned by SHA-256 digest.
Raw scanner output is never persisted because secret scanners can emit secrets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ScannerExecutionError(RuntimeError):
    """Scanner runtime or output validation failed."""


@dataclass(frozen=True)
class ScannerResult:
    scanner: str
    exit_code: int
    evidence_digest: str
    findings: tuple[dict[str, Any], ...]


_IMAGE_DIGEST = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+(?::[A-Za-z0-9_.-]+)?@sha256:[0-9a-f]{64}$")
_MAX_OUTPUT = 20 * 1024 * 1024
_COMMANDS = {
    "semgrep": ["semgrep", "scan", "--json", "--config", "/rules/semgrep.yml", "/src"],
    "gitleaks": ["gitleaks", "dir", "--report-format", "json", "--report-path", "/dev/stdout", "--no-banner", "/src"],
    "trivy": ["trivy", "fs", "--format", "json", "--scanners", "vuln,misconfig,secret",
              "--skip-db-update", "--skip-java-db-update", "--offline-scan", "--output", "-", "/src"],
}


def _severity(value: Any) -> str:
    normalized = str(value or "unknown").upper()
    normalized = {"ERROR": "HIGH", "WARNING": "MEDIUM"}.get(normalized, normalized)
    return normalized if normalized in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"} else "UNKNOWN"


def normalize_findings(scanner: str, raw: bytes) -> tuple[dict[str, Any], ...]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ScannerExecutionError("Scanner output is not valid JSON") from error
    results: list[dict[str, Any]] = []
    if scanner == "semgrep":
        for item in parsed.get("results", []):
            extra = item.get("extra") or {}
            metadata = extra.get("metadata") or {}
            results.append({
                "scanner": scanner, "rule_id": str(item.get("check_id", ""))[:256],
                "severity": _severity(extra.get("severity")),
                "file": str(item.get("path", ""))[:2048],
                "line": max(0, int((item.get("start") or {}).get("line", 0) or 0)),
                "title": str(metadata.get("shortDescription") or item.get("check_id", "Finding"))[:512],
            })
    elif scanner == "gitleaks":
        for item in (parsed if isinstance(parsed, list) else []):
            # Never retain Match, Secret, Entropy or matched source material.
            results.append({
                "scanner": scanner, "rule_id": str(item.get("RuleID", ""))[:256],
                "severity": "HIGH", "file": str(item.get("File", ""))[:2048],
                "line": max(0, int(item.get("StartLine", 0) or 0)),
                "title": str(item.get("Description", "Potential secret"))[:512],
                "fingerprint": str(item.get("Fingerprint", ""))[:256],
            })
    elif scanner == "trivy":
        for target in parsed.get("Results", []) or []:
            groups = (target.get("Vulnerabilities", []) or []) + (target.get("Misconfigurations", []) or []) + (target.get("Secrets", []) or [])
            for item in groups:
                results.append({
                    "scanner": scanner,
                    "rule_id": str(item.get("VulnerabilityID") or item.get("ID") or item.get("RuleID") or "")[:256],
                    "severity": _severity(item.get("Severity")),
                    "file": str(target.get("Target", ""))[:2048],
                    "line": max(0, int((item.get("CauseMetadata") or {}).get("StartLine", 0) or 0)),
                    "title": str(item.get("Title") or item.get("PkgName") or item.get("RuleID") or "Finding")[:512],
                    "fixed_version": str(item.get("FixedVersion", ""))[:128],
                })
    else:
        raise ScannerExecutionError("Scanner is not registered")
    return tuple(results)


class DockerScannerWorker:
    """Run allowlisted scanners inside constrained Docker containers."""

    def __init__(self, image_refs: dict[str, str], *, rules_dir: Path | str,
                 trivy_cache_dir: Path | str, docker_binary: str = "docker",
                 timeout_seconds: int = 900, max_output_bytes: int = _MAX_OUTPUT):
        if set(image_refs) != set(_COMMANDS):
            raise ValueError("Pinned images must be configured for semgrep, gitleaks and trivy")
        if any(not isinstance(image, str) or not _IMAGE_DIGEST.fullmatch(image) for image in image_refs.values()):
            raise ValueError("Every scanner image must be pinned by sha256 digest")
        self.images = dict(image_refs)
        self.rules_dir = Path(rules_dir).resolve(strict=True)
        self.trivy_cache_dir = Path(trivy_cache_dir).resolve(strict=True)
        if not self.rules_dir.is_dir() or not (self.rules_dir / "semgrep.yml").is_file():
            raise ValueError("A local semgrep.yml rules file is required for offline scanning")
        if not self.trivy_cache_dir.is_dir():
            raise ValueError("A pre-populated offline Trivy cache directory is required")
        self.docker_binary = docker_binary
        self.timeout_seconds = max(30, min(int(timeout_seconds), 3600))
        self.max_output_bytes = max(1024, min(int(max_output_bytes), _MAX_OUTPUT))

    def _stop_container(self, container_name: str) -> None:
        # Killing the Docker CLI alone can leave the daemon-owned container alive.
        for args in (["stop", "--time", "2", container_name], ["rm", "--force", container_name]):
            try:
                subprocess.run(
                    [self.docker_binary, *args], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    shell=False, timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

    def run(self, scanner: str, repository: Path | str, *, authorization_check=None) -> ScannerResult:
        if scanner not in _COMMANDS:
            raise ScannerExecutionError("Scanner is not registered")
        source = Path(repository).resolve(strict=True)
        if not source.is_dir():
            raise ScannerExecutionError("Scanner source must be a directory")
        if any("," in str(path) or "\\n" in str(path) for path in (source, self.rules_dir, self.trivy_cache_dir)):
            raise ScannerExecutionError("Scanner mount paths contain unsupported characters")
        scanner_args = list(_COMMANDS[scanner])
        if scanner == "gitleaks" and (self.rules_dir / "gitleaks.toml").is_file():
            scanner_args[1:1] = ["--config", "/rules/gitleaks.toml"]
        container_name = "voiceassistant-security-" + uuid.uuid4().hex
        command = [
            self.docker_binary, "run", "--rm", "--name", container_name,
            "--pull=never", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", "2g", "--cpus", "2",
            "--user", "65532:65532",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=128m",
            "--mount", f"type=bind,src={source},dst=/src,readonly",
            "--mount", f"type=bind,src={self.rules_dir},dst=/rules,readonly",
            "--mount", f"type=bind,src={self.trivy_cache_dir},dst=/cache/trivy,readonly",
            "--env", "TRIVY_CACHE_DIR=/cache/trivy",
            self.images[scanner], *scanner_args,
        ]
        output = bytearray()
        overflow = threading.Event()

        def collect(stream) -> None:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if len(output) + len(chunk) > self.max_output_bytes:
                    overflow.set()
                    return
                output.extend(chunk)

        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, shell=False,
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
            )
        except OSError as error:
            raise ScannerExecutionError("Docker runtime could not be started") from error
        reader = threading.Thread(target=collect, args=(process.stdout,), daemon=True)
        reader.start()
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            if authorization_check is not None:
                try:
                    authorized = authorization_check()
                except Exception as error:
                    self._stop_container(container_name)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    reader.join(timeout=5)
                    raise ScannerExecutionError("Authorization revalidation failed; scan terminated") from error
                if not authorized:
                    self._stop_container(container_name)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    reader.join(timeout=5)
                    raise ScannerExecutionError("Authorization was revoked during scan execution")
            if overflow.is_set():
                self._stop_container(container_name)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                reader.join(timeout=5)
                raise ScannerExecutionError("Scanner output exceeded the configured limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._stop_container(container_name)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                reader.join(timeout=5)
                raise ScannerExecutionError("Scanner exceeded its execution time limit")
            try:
                exit_code = process.wait(timeout=min(1.0, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        reader.join(timeout=10)
        if reader.is_alive():
            self._stop_container(container_name)
            process.kill()
            process.wait()
            raise ScannerExecutionError("Scanner output stream did not close")
        if exit_code not in {0, 1}:
            raise ScannerExecutionError(f"Scanner failed with exit code {exit_code}")
        raw = bytes(output)
        return ScannerResult(
            scanner=scanner, exit_code=exit_code,
            evidence_digest=hashlib.sha256(raw).hexdigest(),
            findings=normalize_findings(scanner, raw),
        )

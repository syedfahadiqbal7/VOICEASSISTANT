"""Host-side GitHub project analyzer (Career Phase 1 / Phase B).

Goes beyond listing repos: for each relevant repository it reads the language
breakdown (by bytes, from the GitHub API), the README, and the file tree, then
VERIFIES claimed technologies against actual files. It explicitly flags
"README claims X but no code evidence found", because a feature appearing in a
README is not proof it was implemented.

Public data needs no token. Set the GITHUB_TOKEN environment variable to raise
rate limits or reach private repos; the token value is never printed.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from tools.base import BaseTool

_API = "https://api.github.com"
_UA = "VoiceAssistant-CareerAnalyzer"  # generic UA (no personal data)

# Evidence rules: substring found in a lowercased repo file path -> technology.
_FILE_EVIDENCE: List[Tuple[str, str]] = [
    (".csproj", ".NET / C#"), (".sln", ".NET / C#"), (".cs", "C#"),
    ("dockerfile", "Docker"), ("docker-compose", "Docker Compose"),
    (".tf", "Terraform"), ("helm", "Helm/Kubernetes"),
    ("requirements.txt", "Python"), ("pyproject.toml", "Python"), (".py", "Python"),
    ("package.json", "Node.js"), (".ts", "TypeScript"), (".tsx", "React/TS"),
    (".jsx", "React"), ("pom.xml", "Java/Maven"), (".java", "Java"),
    ("pubspec.yaml", "Flutter/Dart"), (".dart", "Dart"),
    (".sql", "SQL"), (".ipynb", "Notebook/ML"), ("go.mod", "Go"),
    (".github/workflows", "CI/CD (GitHub Actions)"),
]
# README claim keyword -> (label, evidence substrings that would confirm it)
_CLAIM_RULES: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("rag", "RAG", ("embed", "vector", "faiss", "chroma", "retriev", "rag")),
    ("llm", "LLM/GenAI", ("openai", "langchain", "llama", "ollama", "transformers",
                          "anthropic", "llm", "gpt")),
    ("microservice", "Microservices", ("dockerfile", "docker-compose", "helm",
                                       "service", "api", ".proto")),
    ("kubernetes", "Kubernetes", ("k8s", "helm", "deployment.yaml", "kustomization")),
    ("docker", "Docker", ("dockerfile", "docker-compose")),
    ("azure", "Azure", ("azure", ".bicep", "azure-pipelines")),
    ("terraform", "Terraform", (".tf",)),
]
_TEST_HINTS = ("test", "spec", "__tests__")


def _api_get(path_or_url: str, token: str) -> Tuple[int, Any, Dict[str, str]]:
    url = path_or_url if path_or_url.startswith("http") else f"{_API}{path_or_url}"
    headers = {"User-Agent": _UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec - fixed api.github.com
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            try:
                return resp.status, json.loads(body.decode("utf-8")), hdrs
            except (json.JSONDecodeError, UnicodeDecodeError):
                return resp.status, body, hdrs
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return exc.code, None, hdrs
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, None, {}


def _parse_user(text: str) -> str:
    t = (text or "").strip()
    m = re.search(r"github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)", t, re.I)
    if m:
        return m.group(1)
    m = re.fullmatch(r"@?([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)", t)
    return m.group(1) if m else ""


def _decode_readme(payload: Any) -> str:
    if not isinstance(payload, dict) or payload.get("encoding") != "base64":
        return ""
    import base64
    try:
        return base64.b64decode(payload.get("content", "")).decode("utf-8", "ignore")
    except Exception:
        return ""


def _tree_paths(owner: str, repo: str, branch: str, token: str) -> Tuple[List[str], bool]:
    status, data, _ = _api_get(f"/repos/{owner}/{repo}/git/trees/{branch}?recursive=1", token)
    if status != 200 or not isinstance(data, dict):
        return [], False
    paths = [t.get("path", "").lower() for t in data.get("tree", [])
             if isinstance(t, dict) and t.get("type") == "blob"]
    return paths, bool(data.get("truncated"))


def _evidence_from_paths(paths: List[str]) -> List[str]:
    found: List[str] = []
    for needle, label in _FILE_EVIDENCE:
        if label not in found and any(needle in p for p in paths):
            found.append(label)
    return found


class GitHubAnalyzeTool(BaseTool):
    @property
    def name(self) -> str:
        return "github_analyze"

    @property
    def description(self) -> str:
        return (
            "Analyze a GitHub user's public repositories for a CV/portfolio. For "
            "each relevant repo it reports verified languages (by bytes), tech "
            "detected from actual files (.NET, Docker, Python, SQL, CI/CD, tests...), "
            "architecture/senior signals, and flags README claims (RAG, LLM, "
            "microservices, Kubernetes) that have NO code evidence. No token needed "
            "for public data (set GITHUB_TOKEN for higher limits/private repos). "
            "Use when auditing or building a CV from GitHub work."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "username_or_url": {"type": "string",
                                    "description": "GitHub username or profile URL."},
                "max_repos": {"type": "integer",
                              "description": "Repos to deep-analyze (default 6, max 12)."},
            },
            "required": ["username_or_url"],
        }

    def execute(self, username_or_url: str = "", max_repos: int = 6, **_ignored) -> Dict[str, Any]:
        user = _parse_user(username_or_url)
        if not user:
            return {"content": f"Could not parse a GitHub username from: {username_or_url}",
                    "is_error": True}
        try:
            limit = max(1, min(int(max_repos), 12))
        except (TypeError, ValueError):
            limit = 6
        token = os.environ.get("GITHUB_TOKEN", "").strip()

        status, repos, hdrs = _api_get(
            f"/users/{user}/repos?per_page=100&sort=pushed&type=owner", token)
        if status == 404:
            return {"content": f"GitHub user not found: {user}", "is_error": True}
        if status == 403 and hdrs.get("x-ratelimit-remaining") == "0":
            return {"content": "GitHub API rate limit reached. Set GITHUB_TOKEN or retry later.",
                    "is_error": False}
        if status == 0 or not isinstance(repos, list):
            return {"content": "Could not reach the GitHub API (network error).",
                    "is_error": False}
        if not repos:
            return {"content": f"No public repositories found for {user}.", "is_error": False}

        # Rank by signal: stars, then recent push; skip forks and archived.
        active = [r for r in repos if isinstance(r, dict)
                  and not r.get("fork") and not r.get("archived")]
        active.sort(key=lambda r: (r.get("stargazers_count", 0), r.get("pushed_at", "")),
                    reverse=True)
        selected = active[:limit]

        lines: List[str] = [
            f"GITHUB ANALYSIS — {user}  ({len(active)} active repos, analyzing {len(selected)})",
            "Tech is VERIFIED from real files/languages. README-only claims are flagged.",
            "",
        ]
        for r in selected:
            name = r.get("name", "?")
            lines.append(f"## {name}")
            if r.get("description"):
                lines.append(f"  {r['description'].strip()[:200]}")
            lines.append(f"  stars {r.get('stargazers_count', 0)} | "
                         f"updated {str(r.get('pushed_at', ''))[:10]} | "
                         f"{r.get('html_url', '')}")

            owner_login = (r.get("owner") or {}).get("login", user)
            branch = r.get("default_branch", "main")

            lang_status, langs, _ = _api_get(f"/repos/{owner_login}/{name}/languages", token)
            if lang_status == 200 and isinstance(langs, dict) and langs:
                total = sum(v for v in langs.values() if isinstance(v, int)) or 1
                top = sorted(langs.items(), key=lambda kv: kv[1], reverse=True)[:5]
                lines.append("  Languages (verified): "
                             + ", ".join(f"{k} {round(100*v/total)}%" for k, v in top))

            paths, truncated = _tree_paths(owner_login, name, branch, token)
            if paths:
                tech = _evidence_from_paths(paths)
                if tech:
                    lines.append("  Tech evidence: " + ", ".join(tech))
                if any(h in p for p in paths for h in _TEST_HINTS):
                    lines.append("  Tests: present")
                else:
                    lines.append("  Tests: none detected")
                if truncated:
                    lines.append("  (file tree large; evidence from a partial scan)")

            rd_status, rd_payload, _ = _api_get(f"/repos/{owner_login}/{name}/readme", token)
            readme = _decode_readme(rd_payload) if rd_status == 200 else ""
            if readme:
                rlow = readme.lower()
                path_blob = " ".join(paths)
                unverified: List[str] = []
                for kw, label, evidence in _CLAIM_RULES:
                    # Claim appears in the README but no file path backs it up.
                    if kw in rlow and not any(e in path_blob for e in evidence):
                        unverified.append(label)
                if unverified:
                    lines.append("  ⚠ README claims without code evidence: "
                                 + ", ".join(dict.fromkeys(unverified)))
            else:
                lines.append("  (no README)")
            lines.append("")

        lines.append("## Notes")
        lines.append("- Languages % and tech come from the repo's actual files, not the README.")
        lines.append("- A flagged claim may still be real (private code, external service) — "
                     "verify before putting it on the CV.")
        remaining = hdrs.get("x-ratelimit-remaining")
        if remaining is not None:
            lines.append(f"- GitHub API calls remaining this window: {remaining}"
                         + ("" if token else " (set GITHUB_TOKEN to raise the limit)"))
        return {"content": "\n".join(lines), "is_error": False}

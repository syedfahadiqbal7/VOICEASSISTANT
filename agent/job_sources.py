"""Job discovery sources for Career Phase 2 (key-gated, opt-in, no scraping).

Three sources, each returning normalized job dicts for the matcher/store:
  * **Adzuna**  — official JSON search API (needs an app id + app key).
  * **Jooble**  — official JSON search API (needs an api key).
  * **email**   — parses job-alert emails you already receive, via the existing
                  read-only mail reader. No credentials of its own.

Secrets rule (same spine as :mod:`agent.llm_client`): API keys come ONLY from
environment variables, never from the config file. The non-secret config lives in
the git-ignored ``history/job_sources.json`` (enabled flags, Adzuna country,
default query/location). Any key-looking field found in that file is ignored with
a warning, never used and never persisted.

Environment variables:
  * ``VOICEASSISTANT_ADZUNA_APP_ID`` + ``VOICEASSISTANT_ADZUNA_APP_KEY``
  * ``VOICEASSISTANT_JOOBLE_API_KEY``

This module only performs **search reads** and only sends generic search terms
(role keywords + location) — never the user's name, email or any profile PII. It
never applies to or submits anything.
"""
from __future__ import annotations

import os
import re
from html import unescape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlparse

import requests

from config import BASE_DIR
from agent.storage import load_json

JOB_SOURCES_FILE = BASE_DIR / "history" / "job_sources.json"

_TIMEOUT = (3.05, 20.0)
_MAX_BYTES = 1_024 * 1024
_MAX_PER_SOURCE = 50
_DESC_CAP = 8000

_ADZUNA_COUNTRIES = {
    "gb", "us", "at", "au", "be", "br", "ca", "ch", "de", "es", "fr", "in",
    "it", "mx", "nl", "nz", "pl", "sg", "za",
}
# Hrefs that look like an actual job posting (used by the email-alert parser).
_JOB_URL_HINTS = (
    "/job", "/jobs/", "viewjob", "jk=", "/vacancy", "/vacancies", "/jobview",
    "/job-detail", "currentjobid", "/jobs?", "jobid", "/apply", "/careers/",
    "/jdp", "/position", "/opening", "/listing", "gh_jid", "lever.co", "/o/",
)
# Obvious non-posting links to never treat as jobs, even on a job-board domain.
_NON_JOB_URL_HINTS = (
    "unsubscribe", "/privacy", "/settings", "/preferences", "/account",
    "/help", "/terms", "/login", "mailto:", "/notification",
)
# Query parameters that are tracking noise, stripped before de-duplicating URLs.
_TRACKING_PARAM = re.compile(
    r"^(utm|mc|trk|ref|referer|src|source|campaign|cid|gclid|fbclid|_hs|igshid)(_.*)?$",
    re.IGNORECASE,
)
_TITLE_ROLE_HINTS = (
    "engineer", "developer", "architect", "manager", "analyst", "consultant",
    "lead", "specialist", "administrator", "designer", "scientist", "officer",
    "director", "head", "devops", "sre", "programmer",
)


class JobSourceError(RuntimeError):
    """Sanitized job-source failure (never contains an API key)."""


# --------------------------------------------------------------------------- #
# Config (non-secret) + key loading (env only)
# --------------------------------------------------------------------------- #

_SECRETISH = ("app_key", "api_key", "app_id", "key", "secret", "token", "password")


def _default_config() -> Dict[str, Any]:
    return {
        "adzuna": {"enabled": True, "country": "gb"},
        "jooble": {"enabled": True},
        "email": {"enabled": True, "newer_than_days": 7, "max_messages": 10,
                  "senders": []},
        "default_queries": [],
        "default_location": "",
        "max_per_source": 20,
    }


def _strip_secrets(obj: Any, found: List[str]) -> Any:
    """Recursively drop any key-looking field from the loaded config."""
    if isinstance(obj, dict):
        clean = {}
        for k, v in obj.items():
            if any(s in str(k).lower() for s in _SECRETISH):
                found.append(str(k))
                continue
            clean[k] = _strip_secrets(v, found)
        return clean
    if isinstance(obj, list):
        return [_strip_secrets(v, found) for v in obj]
    return obj


def load_config() -> Dict[str, Any]:
    """Load the non-secret job-sources config, merged over defaults.

    Any key-looking field in the file is ignored (and reported via a print, like
    the LLM failover config does) — secrets belong in environment variables only.
    """
    cfg = _default_config()
    try:
        raw = load_json(JOB_SOURCES_FILE, default={}, encrypt=False)
    except Exception:
        raw = {}
    if isinstance(raw, dict) and raw:
        found: List[str] = []
        raw = _strip_secrets(raw, found)
        if found:
            print("[JobSources] Ignoring key-like fields in history/job_sources.json "
                  f"({', '.join(sorted(set(found)))}); use environment variables for API keys.")
        for key, value in raw.items():
            if isinstance(cfg.get(key), dict) and isinstance(value, dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def _adzuna_keys() -> Optional[Tuple[str, str]]:
    app_id = (os.getenv("VOICEASSISTANT_ADZUNA_APP_ID") or "").strip()
    app_key = (os.getenv("VOICEASSISTANT_ADZUNA_APP_KEY") or "").strip()
    if app_id and app_key:
        return app_id, app_key
    return None


def _jooble_key() -> Optional[str]:
    key = (os.getenv("VOICEASSISTANT_JOOBLE_API_KEY") or "").strip()
    return key or None


def source_status(config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Report, without secrets, which sources are configured and enabled."""
    cfg = config or load_config()
    out = [
        {
            "source": "adzuna",
            "enabled": bool(cfg.get("adzuna", {}).get("enabled", True)),
            "configured": _adzuna_keys() is not None,
            "note": "Set VOICEASSISTANT_ADZUNA_APP_ID and _ADZUNA_APP_KEY (free at adzuna.com/developer).",
        },
        {
            "source": "jooble",
            "enabled": bool(cfg.get("jooble", {}).get("enabled", True)),
            "configured": _jooble_key() is not None,
            "note": "Set VOICEASSISTANT_JOOBLE_API_KEY (free at jooble.org/api/about).",
        },
        {
            "source": "email",
            "enabled": bool(cfg.get("email", {}).get("enabled", True)),
            "configured": None,  # determined at run time from a connected mailbox
            "note": "Parses job-alert emails from a connected Gmail/Outlook (read-only).",
        },
    ]
    return out


# --------------------------------------------------------------------------- #
# HTTP helper
# --------------------------------------------------------------------------- #

def _request_json(method: str, url: str, *, params=None, json_body=None,
                  session: Optional[requests.Session] = None) -> Dict[str, Any]:
    sess = session or requests
    response = None
    try:
        response = sess.request(
            method, url, params=params or {}, json=json_body,
            timeout=_TIMEOUT, allow_redirects=False, stream=True, verify=True,
            headers={"accept": "application/json"},
        )
        if response.status_code != 200:
            raise JobSourceError(f"Job source returned HTTP {response.status_code}")
        raw = response.raw.read(_MAX_BYTES + 1, decode_content=True)
        if len(raw) > _MAX_BYTES:
            raise JobSourceError("Job source response exceeded the size limit")
        import json as _json
        data = _json.loads(raw.decode("utf-8", errors="strict"))
    except JobSourceError:
        raise
    except (requests.RequestException, ValueError, UnicodeDecodeError):
        raise JobSourceError("Job source request failed; check connectivity or keys") from None
    finally:
        if response is not None:
            response.close()
    return data if isinstance(data, dict) else {}


def _clean_text(value: Any, cap: int = _DESC_CAP) -> str:
    text = re.sub(r"\s+", " ", unescape(str(value or ""))).strip()
    return text[:cap]


# --------------------------------------------------------------------------- #
# Adzuna
# --------------------------------------------------------------------------- #

def fetch_adzuna(query: str, location: str = "", *, country: str = "gb",
                 limit: int = 20, session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    keys = _adzuna_keys()
    if keys is None:
        raise JobSourceError("Adzuna not configured (missing app id/key env vars)")
    app_id, app_key = keys
    country = (country or "gb").lower().strip()
    if country not in _ADZUNA_COUNTRIES:
        raise JobSourceError(f"Adzuna does not support country '{country}'")
    limit = max(1, min(int(limit), _MAX_PER_SOURCE))
    url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
    params = {
        "app_id": app_id, "app_key": app_key,
        "what": query or "", "where": location or "",
        "results_per_page": limit, "content-type": "application/json",
    }
    data = _request_json("GET", url, params=params, session=session)
    jobs: List[Dict[str, Any]] = []
    for r in (data.get("results") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        company = ""
        if isinstance(r.get("company"), dict):
            company = r["company"].get("display_name", "") or ""
        loc = ""
        if isinstance(r.get("location"), dict):
            loc = r["location"].get("display_name", "") or ""
        jobs.append({
            "source": "adzuna",
            "external_id": str(r.get("id") or ""),
            "title": _clean_text(r.get("title"), 300),
            "company": _clean_text(company, 200),
            "location": _clean_text(loc, 200),
            "url": str(r.get("redirect_url") or "")[:1000],
            "description": _clean_text(r.get("description")),
            "salary_min": r.get("salary_min") if isinstance(r.get("salary_min"), (int, float)) else None,
            "salary_max": r.get("salary_max") if isinstance(r.get("salary_max"), (int, float)) else None,
            "currency": "",
            "posted": _clean_text(r.get("created"), 40),
        })
    return jobs


# --------------------------------------------------------------------------- #
# Jooble
# --------------------------------------------------------------------------- #

def fetch_jooble(query: str, location: str = "", *, limit: int = 20,
                 session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    key = _jooble_key()
    if key is None:
        raise JobSourceError("Jooble not configured (missing api key env var)")
    limit = max(1, min(int(limit), _MAX_PER_SOURCE))
    url = f"https://jooble.org/api/{key}"
    body = {"keywords": query or "", "location": location or ""}
    data = _request_json("POST", url, json_body=body, session=session)
    jobs: List[Dict[str, Any]] = []
    for r in (data.get("jobs") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        jobs.append({
            "source": "jooble",
            "external_id": str(r.get("id") or ""),
            "title": _clean_text(r.get("title"), 300),
            "company": _clean_text(r.get("company"), 200),
            "location": _clean_text(r.get("location"), 200),
            "url": str(r.get("link") or "")[:1000],
            "description": _clean_text(r.get("snippet")),
            "salary_text": _clean_text(r.get("salary"), 120),
            "posted": _clean_text(r.get("updated"), 40),
        })
    return jobs


# --------------------------------------------------------------------------- #
# Email job-alert parsing (best-effort, read-only)
# --------------------------------------------------------------------------- #

def _domain(sender: str) -> str:
    m = re.search(r"@([\w.-]+)", sender or "")
    return (m.group(1).lower() if m else (sender or "").strip().lower())[:80]


def _looks_like_job_url(url: str) -> bool:
    low = url.lower()
    if not low.startswith("http"):
        return False
    if any(n in low for n in _NON_JOB_URL_HINTS):
        return False
    return any(h in low for h in _JOB_URL_HINTS)


def _canon_url(url: str) -> str:
    """Canonical URL for de-duplication: drop tracking params, keep real ones.

    A job id usually lives in the query (``jk=``, ``jobid=``), so the query is
    kept — only tracking parameters (utm_*, fbclid, ...) are removed.
    """
    try:
        p = urlparse(url)
    except ValueError:
        return url.strip().lower()
    kept = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
            if not _TRACKING_PARAM.match(k)]
    base = f"{p.scheme}://{p.netloc}{p.path}".rstrip("/").lower()
    if kept:
        base += "?" + "&".join(f"{k.lower()}={v.lower()}" for k, v in sorted(kept))
    return base


def _looks_like_title(text: str) -> bool:
    text = text.strip()
    if not (3 <= len(text) <= 160):
        return False
    low = text.lower()
    if any(h in low for h in _TITLE_ROLE_HINTS):
        return True
    # A 2-5 word title-cased phrase is plausibly a role even without a keyword.
    words = text.split()
    return 2 <= len(words) <= 6 and sum(1 for w in words if w[:1].isupper()) >= 2


def parse_job_alert(sender: str, subject: str, body: str,
                    body_type: str = "html", limit: int = 25) -> List[Dict[str, Any]]:
    """Extract candidate postings from one job-alert email. Best-effort.

    Conservative: only emits an entry when it finds a job-looking link paired with
    a plausible title. Never invents a company/location it cannot read. Pure and
    testable; does no network or I/O.
    """
    source = f"email:{_domain(sender)}"
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()

    anchors: List[Tuple[str, str]] = []  # (url, text)
    if (body_type or "html").lower() == "html":
        try:
            from bs4 import BeautifulSoup  # type: ignore
            soup = BeautifulSoup(body or "", "html.parser")
            for a in soup.find_all("a"):
                href = (a.get("href") or "").strip()
                text = _clean_text(a.get_text(" "), 200)
                if href:
                    anchors.append((href, text))
        except Exception:
            anchors = re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', body or "",
                                 re.IGNORECASE | re.DOTALL)
            anchors = [(h, _clean_text(re.sub(r"<[^>]+>", " ", t), 200)) for h, t in anchors]
    else:
        # Plain text: pair a URL with the line above it as a title guess.
        lines = [l.strip() for l in (body or "").splitlines()]
        for i, line in enumerate(lines):
            for url in re.findall(r"https?://\S+", line):
                title = lines[i - 1].strip() if i > 0 else ""
                anchors.append((url, _clean_text(title, 200)))

    for href, text in anchors:
        if len(out) >= limit:
            break
        if not _looks_like_job_url(href):
            continue
        canon = _canon_url(href)
        if canon in seen:
            continue
        if not _looks_like_title(text):
            continue
        seen.add(canon)
        out.append({
            "source": source,
            "external_id": "",
            "title": text,
            "company": "",
            "location": "",
            "url": href[:1000],
            "description": _clean_text(f"{subject} — {text}", 600),
            "posted": "",
        })
    return out


def fetch_email_alerts(*, query: str = "", max_messages: int = 10,
                       newer_than_days: int = 7, senders: Optional[List[str]] = None,
                       store=None, per_alert_limit: int = 25) -> List[Dict[str, Any]]:
    """Pull recent job-alert emails from a connected mailbox and parse postings.

    Read-only. Returns [] (not an error) when no mailbox is connected. ``store``
    is an :class:`IntegrationConnectionStore` (injectable for tests)."""
    from agent.integration_registry import IntegrationConnectionStore
    from agent.email_reader import (
        connected_email_provider, ensure_access_token, fetch_message_bodies,
    )

    store = store or IntegrationConnectionStore()
    provider = connected_email_provider(store)
    if provider is None:
        return []

    token = ensure_access_token(store, provider)
    # Bias the search toward job alerts; callers may pass a role query too.
    base_terms = ["job", "jobs", "vacancy", "alert"]
    senders = senders or []
    q = query.strip()
    messages = fetch_message_bodies(
        provider, token, query=q, max_messages=max_messages,
        newer_than_days=newer_than_days,
    )
    out: List[Dict[str, Any]] = []
    for msg in messages:
        sender = msg.get("sender", "")
        if senders and not any(s.lower() in sender.lower() for s in senders):
            continue
        subj_low = f"{msg.get('subject','')} {sender}".lower()
        # Only parse mails that look like job alerts, unless a specific query was given.
        if not q and not any(t in subj_low for t in base_terms):
            continue
        out.extend(parse_job_alert(
            sender, msg.get("subject", ""), msg.get("body", ""),
            msg.get("body_type", "html"), limit=per_alert_limit,
        ))
    return out


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def discover(queries: List[str], location: str = "", *,
             sources: Optional[List[str]] = None, limit_per_source: int = 20,
             config: Optional[Dict[str, Any]] = None,
             integration_store=None,
             session: Optional[requests.Session] = None) -> Dict[str, Any]:
    """Run the enabled, configured sources and return raw (unscored) jobs.

    Returns ``{"jobs": [...], "sources": {name: {status, count, error?}}}``.
    A source that is disabled or unconfigured is reported, not treated as an
    error, so discovery degrades gracefully.
    """
    cfg = config or load_config()
    queries = [q for q in (queries or []) if q and q.strip()] or [""]
    want = set(s.lower() for s in (sources or ["adzuna", "jooble", "email"]))
    report: Dict[str, Dict[str, Any]] = {}
    jobs: List[Dict[str, Any]] = []

    if "adzuna" in want:
        if not cfg.get("adzuna", {}).get("enabled", True):
            report["adzuna"] = {"status": "disabled", "count": 0}
        elif _adzuna_keys() is None:
            report["adzuna"] = {"status": "not_configured", "count": 0}
        else:
            country = cfg.get("adzuna", {}).get("country", "gb")
            got = 0
            try:
                for q in queries:
                    for job in fetch_adzuna(q, location, country=country,
                                            limit=limit_per_source, session=session):
                        jobs.append(job)
                        got += 1
                report["adzuna"] = {"status": "ok", "count": got}
            except JobSourceError as exc:
                report["adzuna"] = {"status": "error", "count": got, "error": str(exc)}

    if "jooble" in want:
        if not cfg.get("jooble", {}).get("enabled", True):
            report["jooble"] = {"status": "disabled", "count": 0}
        elif _jooble_key() is None:
            report["jooble"] = {"status": "not_configured", "count": 0}
        else:
            got = 0
            try:
                for q in queries:
                    for job in fetch_jooble(q, location, limit=limit_per_source, session=session):
                        jobs.append(job)
                        got += 1
                report["jooble"] = {"status": "ok", "count": got}
            except JobSourceError as exc:
                report["jooble"] = {"status": "error", "count": got, "error": str(exc)}

    if "email" in want:
        email_cfg = cfg.get("email", {})
        if not email_cfg.get("enabled", True):
            report["email"] = {"status": "disabled", "count": 0}
        else:
            try:
                got_jobs = fetch_email_alerts(
                    query="",
                    max_messages=int(email_cfg.get("max_messages", 10)),
                    newer_than_days=int(email_cfg.get("newer_than_days", 7)),
                    senders=email_cfg.get("senders") or [],
                    store=integration_store,
                )
                if not got_jobs and integration_store is None:
                    # Distinguish "no mailbox" from "mailbox but nothing found".
                    from agent.integration_registry import IntegrationConnectionStore
                    from agent.email_reader import connected_email_provider
                    if connected_email_provider(IntegrationConnectionStore()) is None:
                        report["email"] = {"status": "no_mailbox", "count": 0}
                    else:
                        report["email"] = {"status": "ok", "count": 0}
                else:
                    jobs.extend(got_jobs)
                    report["email"] = {"status": "ok", "count": len(got_jobs)}
            except Exception as exc:  # email/network issues must not crash discovery
                report["email"] = {"status": "error", "count": 0, "error": str(exc)[:200]}

    return {"jobs": jobs, "sources": report}


def any_source_available(config: Optional[Dict[str, Any]] = None,
                         integration_store=None) -> bool:
    """True if at least one discovery source can actually run.

    A source is usable when it is enabled AND reachable: Adzuna/Jooble need their
    env keys; email needs a connected mailbox. Used to gate the recurring
    automation so it is not scheduled with nothing to query.
    """
    cfg = config or load_config()
    if cfg.get("adzuna", {}).get("enabled", True) and _adzuna_keys() is not None:
        return True
    if cfg.get("jooble", {}).get("enabled", True) and _jooble_key() is not None:
        return True
    if cfg.get("email", {}).get("enabled", True):
        try:
            from agent.integration_registry import IntegrationConnectionStore
            from agent.email_reader import connected_email_provider
            store = integration_store or IntegrationConnectionStore()
            if connected_email_provider(store) is not None:
                return True
        except Exception:
            return False
    return False


def discover_and_store(profile: Dict[str, Any], job_store, queries: List[str],
                       location: str = "", *, config: Optional[Dict[str, Any]] = None,
                       sources: Optional[List[str]] = None, limit_per_source: int = 20,
                       integration_store=None) -> Dict[str, Any]:
    """Run discovery, score every hit against ``profile``, and save to the store.

    Shared by the ``job_discover`` tool and the recurring discovery automation so
    both score and persist identically. Returns ``{added, updated, sources, top,
    scored}``. Never contacts a job board beyond the official search APIs and
    never applies to anything.
    """
    from agent.job_matcher import score_job

    result = discover(queries, location, sources=sources,
                      limit_per_source=limit_per_source, config=config,
                      integration_store=integration_store)
    scored: List[Dict[str, Any]] = []
    for job in result.get("jobs") or []:
        try:
            s = score_job(profile, job)
            job.update({
                "score": s["score"], "matched_skills": s["matched_skills"],
                "missing_skills": s["missing_skills"], "fit_reasons": s["fit_reasons"],
            })
        except Exception:
            pass
        scored.append(job)

    if scored:
        counts = job_store.bulk_add(scored)
    else:
        counts = {"added": 0, "updated": 0}
    top = sorted(scored, key=lambda j: (j.get("score") or 0), reverse=True)[:8]
    return {
        "added": counts["added"], "updated": counts["updated"],
        "sources": result.get("sources") or {}, "top": top, "scored": scored,
    }

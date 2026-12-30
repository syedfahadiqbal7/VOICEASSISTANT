"""Tests for email<->tracker linking (read-only, deterministic, gate-respecting)."""
import pytest


def _jobs():
    return [
        {"id": "job_aaa", "company": "Mashreq Bank", "title": "Solution Architect", "status": "new"},
        {"id": "job_bbb", "company": "Emirates NBD", "title": "Tech Lead", "status": "applied"},
        {"id": "job_ccc", "company": "Old Corp", "title": "Dev", "status": "archived"},
    ]


def test_norm_and_match():
    from agent.email_job_link import _norm_company, _companies_match
    assert _norm_company("Mashreq Bank Ltd.") == "mashreq bank"
    assert _norm_company("ACME, Inc.") == "acme"
    assert _companies_match("mashreq bank", "mashreq")        # substring, >=4
    assert not _companies_match("a", "acme")                  # too short
    assert not _companies_match("google", "microsoft")


def test_match_suggests_status_command():
    from agent.email_job_link import link_emails_to_jobs
    items = [{"company": "Mashreq", "category": "interview_invite", "subject": "Interview"}]
    res = link_emails_to_jobs(items, _jobs())
    assert len(res["matched"]) == 1
    m = res["matched"][0]
    assert m["job_id"] == "job_aaa" and m["suggested_status"] == "applied"
    assert m["command"] == "job_set_status job_aaa applied"


def test_no_command_when_status_already_or_terminal():
    from agent.email_job_link import link_emails_to_jobs
    # Emirates NBD is already 'applied' -> interview_invite suggests 'applied' -> no change.
    res = link_emails_to_jobs([{"company": "Emirates NBD", "category": "interview_invite"}], _jobs())
    assert res["matched"][0]["command"] == ""
    # Old Corp is archived (terminal) -> never suggest a change.
    res2 = link_emails_to_jobs([{"company": "Old Corp", "category": "rejection"}], _jobs())
    assert res2["matched"][0]["command"] == ""


def test_rejection_and_outreach_commands():
    from agent.email_job_link import link_emails_to_jobs
    rej = link_emails_to_jobs([{"company": "Mashreq", "category": "rejection"}], _jobs())
    assert rej["matched"][0]["command"] == "job_set_status job_aaa rejected"
    out = link_emails_to_jobs([{"company": "Mashreq", "category": "recruiter_outreach"}], _jobs())
    assert out["matched"][0]["command"] == "job_set_status job_aaa interested"


def test_new_company_and_unresolved():
    from agent.email_job_link import link_emails_to_jobs
    res = link_emails_to_jobs([
        {"company": "BrandNew Co", "category": "recruiter_outreach", "subject": "Hi"},
        {"company": "BrandNew Co", "category": "recruiter_outreach"},   # dedup
        {"company": "", "category": "offer"},                           # unresolved
    ], _jobs())
    assert len(res["new_companies"]) == 1
    assert res["new_companies"][0]["company"] == "BrandNew Co"
    assert res["unresolved"] == 1


def test_render_sections():
    from agent.email_job_link import build_link_report, render_link_report
    report = build_link_report([
        {"company": "Mashreq", "category": "interview_invite", "subject": "Interview"},
        {"company": "BrandNew Co", "category": "recruiter_outreach", "subject": "Hi"},
    ], _jobs())
    text = render_link_report(report)
    assert "MATCHED" in text and "NEW" in text
    assert "job_set_status job_aaa applied" in text
    assert "never written automatically" in text.lower()
    assert "untrusted" in text.lower()


def test_tool_no_provider(monkeypatch):
    from tools.email_link_tools import EmailJobLinkTool

    class _Store:  # pretends nothing connected
        pass

    import agent.email_reader as er
    monkeypatch.setattr(er, "connected_email_provider", lambda store: None)
    out = EmailJobLinkTool(integration_store_factory=lambda: _Store()).execute()
    assert not out.get("is_error")
    assert "No email account is connected" in out["content"]


def test_tool_links_fetched_emails(monkeypatch):
    from tools.email_link_tools import EmailJobLinkTool
    import agent.email_reader as er

    monkeypatch.setattr(er, "connected_email_provider", lambda store: "google")
    monkeypatch.setattr(er, "ensure_access_token", lambda store, provider: "tok")
    monkeypatch.setattr(er, "fetch_message_bodies", lambda *a, **k: [
        {"sender": "Recruiter <talent@mashreq.com>", "subject": "Interview invitation",
         "body": "We would like to invite you to an interview for the Solution Architect role.",
         "received": "2026-12-20"},
    ])

    class _Jobs:
        def list_jobs(self, limit=200):
            return _jobs()

    out = EmailJobLinkTool(integration_store_factory=lambda: object(),
                           profile_store_factory=None,
                           job_store_factory=lambda: _Jobs()).execute()
    assert not out.get("is_error")
    assert "MATCHED" in out["content"] and "Mashreq" in out["content"]


def test_outcome_routing_link_vs_triage():
    from agent.outcome_compiler import OutcomeCompiler
    c = OutcomeCompiler()
    assert c.compile("link my recruiter emails to my tracked jobs")["steps"][0]["tool"] == "email_job_link"
    assert c.compile("match recruiter emails to jobs")["steps"][0]["tool"] == "email_job_link"
    # Plain triage still routes to triage, not the linker.
    assert c.compile("triage my recruiter emails")["steps"][0]["tool"] == "recruiter_triage"

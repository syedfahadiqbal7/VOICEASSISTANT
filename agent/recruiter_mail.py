"""Deterministic classification, extraction and reply-drafting for recruiter mail.

This module is pure (stdlib only) and holds NO network or send code. It turns
already-fetched, read-only message fields into:
  * a category (interview invite, recruiter outreach, assessment, offer,
    rejection, status update, or other),
  * a few best-effort extracted fields (recruiter name/email, company, role),
  * a professional, honest DRAFT reply the user reviews and sends themselves.

SECURITY
--------
Email subjects and bodies are UNTRUSTED content. This module never executes or
obeys anything found inside them; it only pattern-matches keywords and copies a
few short, sanitized fields into a draft the *user* will send.

The reply recipient is parsed ONLY from the message's From/sender header
(transport metadata), never from an address written in the body — so a "please
reply to <other address>" line in the body can never redirect a draft. Every
field copied into a draft is stripped of CR/LF and control characters and length-
capped, so nothing can inject extra headers into a subject or recipient.

Drafts are deliberately template-based (not model-generated): a recruiter reply
is a real outbound message, so it must never contain invented availability,
salary figures or commitments. Specifics the user must decide are left as clearly
marked ``[placeholders]`` for them to fill in before sending.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

# Categories in priority order (first match wins).
CATEGORIES = (
    "offer", "rejection", "interview_invite", "assessment",
    "recruiter_outreach", "status_update", "other",
)

_SIGNALS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("offer", (
        "pleased to offer", "offer letter", "we are offering", "job offer",
        "formal offer", "compensation package", "extend an offer",
    )),
    ("rejection", (
        "unfortunately", "not moving forward", "will not be moving",
        "decided not to proceed", "other candidates", "regret to inform",
        "unable to progress", "not be progressing", "position has been filled",
        "no longer under consideration",
    )),
    ("interview_invite", (
        "interview", "phone screen", "video call", "schedule a call",
        "set up a call", "book a time", "your availability", "are you available",
        "calendly", "meet with", "speak with you", "next round", "chat about",
    )),
    ("assessment", (
        "assessment", "coding test", "take-home", "take home", "technical test",
        "hackerrank", "codility", "coding challenge", "online test", "exercise",
    )),
    ("recruiter_outreach", (
        "came across your profile", "reaching out", "opportunity", "vacancy",
        "open role", "open position", "we are hiring", "i'm a recruiter",
        "talent acquisition", "your background", "would you be interested",
        "exciting role", "new role",
    )),
    ("status_update", (
        "received your application", "application status", "thanks for applying",
        "thank you for applying", "update on your application",
        "your application for",
    )),
)

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_GENERIC_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "proton.me", "protonmail.com",
    "aol.com", "mail.com", "gmx.com", "zoho.com",
}
_ROLE_RE = re.compile(
    r"(?:for the|for a|the role of|the position of|regarding the|about the|our)\s+"
    r"([A-Za-z][A-Za-z0-9 /&.+#-]{2,60}?)\s+"
    r"(?:role|position|opportunity|opening|vacancy|job)",
    re.IGNORECASE,
)
_ACTION = {
    "offer": "Review the offer and respond.",
    "rejection": "No reply required; optionally thank them and keep the door open.",
    "interview_invite": "Confirm your availability for the interview.",
    "assessment": "Acknowledge and ask for the deadline / format.",
    "recruiter_outreach": "Decide whether you're interested and reply.",
    "status_update": "No action needed; note it.",
    "other": "Read and decide.",
}


def _clean(text: Any, limit: int = 200) -> str:
    """Collapse whitespace and strip control chars so a value is header-safe."""
    value = "" if text is None else str(text)
    value = value.replace("\r", " ").replace("\n", " ")
    value = "".join(ch for ch in value if ch == " " or ord(ch) >= 0x20)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def parse_address(from_header: Any) -> str:
    """Return the first valid email address from a From/sender header, else ''.

    Only transport metadata is parsed here; callers must never source a reply
    recipient from message body text.
    """
    match = _EMAIL_RE.search(str(from_header or ""))
    if not match:
        return ""
    address = match.group(0).strip().strip(".")
    return address if len(address) <= 254 and _EMAIL_RE.fullmatch(address) else ""


def parse_display_name(from_header: Any) -> str:
    """Best-effort human name from a 'Name <email>' header (sanitized)."""
    raw = str(from_header or "")
    name = raw.split("<", 1)[0].strip().strip('"').strip()
    if "@" in name or not name:
        # No display name; fall back to the local part of the address.
        address = parse_address(raw)
        name = address.split("@", 1)[0].replace(".", " ").replace("_", " ").title() if address else ""
    return _clean(name, 80)


def _company_from_email(address: str) -> str:
    if "@" not in address:
        return ""
    domain = address.rsplit("@", 1)[1].lower()
    if domain in _GENERIC_DOMAINS:
        return ""
    label = domain.split(".")[0]
    label = re.sub(r"[^a-z0-9]+", " ", label).strip()
    return label.title() if label else ""


def classify(subject: Any, body: Any) -> str:
    """Return the best-matching category for a message (priority order)."""
    haystack = f"{_clean(subject, 400)} \n {str(body or '')[:8000]}".lower()
    for category, phrases in _SIGNALS:
        if any(phrase in haystack for phrase in phrases):
            return category
    return "other"


def extract_fields(sender: Any, subject: Any, body: Any) -> Dict[str, str]:
    """Extract best-effort recruiter/role/company fields (all sanitized)."""
    address = parse_address(sender)
    name = parse_display_name(sender)
    company = _company_from_email(address)
    text = f"{_clean(subject, 400)}. {str(body or '')[:4000]}"
    role = ""
    m = _ROLE_RE.search(text)
    if m:
        role = _clean(m.group(1), 80)
    return {
        "recruiter_email": address,
        "recruiter_name": name,
        "company": company,
        "role": role,
    }


def _signature(profile: Mapping[str, Any]) -> str:
    personal = (profile or {}).get("personal") or {}
    return _clean(personal.get("full_name"), 120) or "[Your name]"


def _greeting(fields: Mapping[str, str]) -> str:
    name = fields.get("recruiter_name") or ""
    first = name.split(" ")[0] if name else ""
    return f"Hi {first}," if first else "Hello,"


def _role_phrase(fields: Mapping[str, str]) -> str:
    role = fields.get("role") or ""
    company = fields.get("company") or ""
    if role and company:
        return f"the {role} role at {company}"
    if role:
        return f"the {role} role"
    if company:
        return f"the role at {company}"
    return "the role"


def build_draft(category: str, fields: Mapping[str, str],
                subject: Any, profile: Mapping[str, Any]) -> Dict[str, str]:
    """Build a {to, subject, body, editable} draft reply for a category.

    The body is a professional template with [placeholders] for anything the user
    must decide (availability, salary, a yes/no). It never states facts the
    profile does not contain. ``to`` is the recruiter's own address; ``subject``
    is a sanitized Re: of theirs.
    """
    to = fields.get("recruiter_email", "")
    subj = _clean(subject, 180)
    reply_subject = subj if subj.lower().startswith("re:") else (f"Re: {subj}" if subj else "Re: your email")
    reply_subject = _clean(reply_subject, 190)
    greeting = _greeting(fields)
    rolep = _role_phrase(fields)
    sign = _signature(profile)

    if category == "interview_invite":
        body = (
            f"{greeting}\n\n"
            f"Thank you for the invitation to interview for {rolep}. I'd be glad to meet.\n\n"
            f"I'm available [add 2\u20133 time windows in your timezone]. Please let me know "
            f"what works best and whether the interview will be by phone or video "
            f"(and the platform).\n\n"
            f"Looking forward to it.\n\nBest regards,\n{sign}"
        )
    elif category == "assessment":
        body = (
            f"{greeting}\n\n"
            f"Thank you \u2014 happy to complete the assessment for {rolep}. Could you confirm "
            f"the format, the expected time to complete, and the deadline?\n\n"
            f"I'll get it back to you promptly.\n\nBest regards,\n{sign}"
        )
    elif category == "recruiter_outreach":
        body = (
            f"{greeting}\n\n"
            f"Thanks for reaching out about {rolep}. I'd be interested to learn more.\n\n"
            f"Could you share the key details \u2014 responsibilities, team, location / work mode, "
            f"and the salary range? [Confirm your interest and add any must-haves.]\n\n"
            f"Best regards,\n{sign}"
        )
    elif category == "offer":
        body = (
            f"{greeting}\n\n"
            f"Thank you very much for the offer for {rolep} \u2014 I really appreciate it.\n\n"
            f"[Confirm acceptance, or ask for the written details you need: base, bonus, "
            f"start date, and anything you'd like to discuss.] Could you send the formal "
            f"offer letter so I can review it?\n\n"
            f"Best regards,\n{sign}"
        )
    elif category == "rejection":
        body = (
            f"{greeting}\n\n"
            f"Thank you for letting me know, and for considering me for {rolep}. "
            f"I appreciate the time your team spent.\n\n"
            f"If any future roles fit my background, I'd be glad to stay in touch.\n\n"
            f"Best regards,\n{sign}"
        )
    elif category == "status_update":
        body = (
            f"{greeting}\n\n"
            f"Thank you for the update on {rolep}. [Optional: ask about expected timelines "
            f"or next steps.]\n\n"
            f"Best regards,\n{sign}"
        )
    else:  # other
        body = (
            f"{greeting}\n\n"
            f"Thank you for your email. [Add your reply.]\n\n"
            f"Best regards,\n{sign}"
        )

    return {"to": to, "subject": reply_subject, "body": body, "editable": "1"}


def triage(emails: List[Mapping[str, Any]], profile: Mapping[str, Any],
           *, drafts_for: Tuple[str, ...] = (
               "interview_invite", "assessment", "recruiter_outreach", "offer")) -> List[Dict[str, Any]]:
    """Classify a batch of fetched emails and attach a draft to actionable ones.

    Each input item: {sender, subject, body|snippet, received}. Returns one dict
    per recognized recruiter/career email (``other`` is dropped), newest first as
    given, each with category, fields, action, and a draft where a reply helps.
    """
    out: List[Dict[str, Any]] = []
    for item in emails or []:
        if not isinstance(item, Mapping):
            continue
        sender = item.get("sender", "")
        subject = item.get("subject", "")
        body = item.get("body") or item.get("snippet") or ""
        category = classify(subject, body)
        if category == "other":
            continue
        fields = extract_fields(sender, subject, body)
        entry: Dict[str, Any] = {
            "category": category,
            "action": _ACTION.get(category, _ACTION["other"]),
            "subject": _clean(subject, 180),
            "received": _clean(item.get("received"), 60),
            **fields,
        }
        if category in drafts_for and fields.get("recruiter_email"):
            entry["draft"] = build_draft(category, fields, subject, profile)
        out.append(entry)
    return out

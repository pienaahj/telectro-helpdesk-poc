"""Render and hold the first EMAIL-02 clarification in the receive transaction."""

import hashlib
import re
import unicodedata

import frappe

from telephony.email01_parser import LABELS, parse_email01

INTENT_DOCTYPE = "TELECTRO Email Clarification Intent"
TEMPLATE_VERSION = "EMAIL-02-v1"
SUBJECT = "EMAIL-02 | Please clarify your submission"
ORDINARY_SUGGESTIONS = frozenset({"PABX", "Internet Connection", "CCTV", "SIM"})
_EMAIL02_SUBJECT = re.compile(r"^\s*(?:(?:re|fw|fwd)\s*:\s*)*EMAIL-02\s*(?:\||$)", re.IGNORECASE)
_SINGLE_ADDRESS = re.compile(
    r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@[a-zA-Z0-9]+(?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9]+(?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+"
)


def is_single_address(address):
    return bool(address and len(address) <= 140 and _SINGLE_ADDRESS.fullmatch(address))


def is_automated(mail, *, include_echo=True):
    headers = mail.mail
    auto_submitted = headers.get_all("Auto-Submitted", [])
    return (
        any(value.split(";", 1)[0].strip().lower() != "no" for value in auto_submitted)
        or any(header in headers for header in (
            "X-Auto-Generated", "X-Autoreply", "X-Autorespond", "X-Auto-Response-Suppress",
            "List-Id", "List-Unsubscribe", "List-Post", "X-Loop", "X-Failed-Recipients",
        ))
        or any(
            value.strip().lower() in {"bulk", "list", "junk", "auto_reply"}
            for value in headers.get_all("Precedence", [])
        )
        or any(value.replace(" ", "").strip() == "<>" for value in headers.get_all("Return-Path", []))
        or any(part.get_content_type() in {
            "multipart/report", "message/delivery-status", "message/disposition-notification",
        } for part in headers.walk())
        or any("notification" in value.lower() for value in headers.get_all("isnotification", []))
        or (include_echo and bool(_EMAIL02_SUBJECT.match(mail.subject)))
    )


def render_clarification(values, outstanding, suggestions):
    """Return plain text only when the entire draft round-trips as intended."""
    if not outstanding:
        return None
    values = {key: value for key, value in values.items() if key not in outstanding and value}
    if values.get("request_type") == "Faults":
        values["request_type"] = "Fault Report"
    if any(
        unicodedata.category(char).startswith("C") and char not in "\n\t"
        for value in values.values() for char in value
    ):
        return None

    labels = [label for label, key in LABELS.items() if key in outstanding]
    lines = [
        "We need more information about your email submission.",
        "Reply above the quoted message with just these labelled fields:",
        *(f"- {label}" for label in labels),
    ]
    for field, value in suggestions.items():
        if field == "service_area" and field in outstanding and value in ORDINARY_SUGGESTIONS:
            lines += ["", f"Advisory Service Area suggestion — {value}. Please confirm or choose another area."]
    expected = {key: values.get(key, "") for key in LABELS.values()}
    lines += [
        "", "--- BEGIN EMAIL-01 ---",
        *(f"{label}: {expected[key]}" for label, key in LABELS.items()),
        "--- END EMAIL-01 ---",
    ]
    body = "\n".join(lines)
    parsed = parse_email01(subject=SUBJECT, plain_text=body)
    if not parsed.recognized or parsed.findings or parsed.values != expected:
        return None
    return body


def _event_key(pending_name):
    return hashlib.sha256(f"EMAIL-02:initial:{pending_name}".encode()).hexdigest()


def finish_clarification(pending_name, *, actionable, recipient, body, receipt=None, revision=None):
    """Preserve the first draft and supersede it under the caller's pending lock."""
    event = _event_key(pending_name)
    row = frappe.db.get_value(INTENT_DOCTYPE, event, ["pending_intake", "status"], as_dict=True, for_update=True)
    if row:
        if row.pending_intake != pending_name:
            raise ValueError("EMAIL-02 intent refers to a different pending intake.")
        if actionable and row.status == "Held":
            frappe.db.set_value(INTENT_DOCTYPE, event, "status", "Superseded")
    elif body and not actionable:
        capture_clarification(pending_name, recipient, body, receipt=receipt, revision=revision)


def capture_clarification(pending_name, recipient, body, *, receipt=None, revision=None):
    event_key = _event_key(pending_name)
    identity = {
        "event_key": event_key,
        "pending_intake": pending_name,
        "recipient": recipient,
        "template_version": TEMPLATE_VERSION,
        "rendered_subject": SUBJECT,
        "rendered_body": body,
    }
    if receipt:
        identity.update(inbound_receipt=receipt, thread_revision=revision)

    def verify(existing):
        if not existing or any(existing.get(key) != value for key, value in identity.items()):
            raise ValueError("Existing EMAIL-02 intent has conflicting identity or content")
        return event_key

    if frappe.db.exists(INTENT_DOCTYPE, event_key):
        existing = frappe.db.get_value(INTENT_DOCTYPE, event_key, list(identity), as_dict=True, for_update=True)
        return verify(existing)
    try:
        frappe.get_doc({"doctype": INTENT_DOCTYPE, **identity, "status": "Held"}).insert(ignore_permissions=True)
    except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
        existing = frappe.db.get_value(INTENT_DOCTYPE, event_key, list(identity), as_dict=True, for_update=True)
        if not existing:
            raise
        return verify(existing)
    return event_key

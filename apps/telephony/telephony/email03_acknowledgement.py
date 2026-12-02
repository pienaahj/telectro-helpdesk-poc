"""Render and hold the registration acknowledgement in the receive transaction."""

import hashlib
import re

import frappe

from telephony.customer_portal_ticket_type import SERVICE_REQUEST
from telephony.time_booking_assignment_history import _canonical_ticket_identity

INTENT_DOCTYPE = "TELECTRO Email Acknowledgement Intent"
TEMPLATE_VERSION = "EMAIL-03-v1"
IMMUTABLE_FIELDS = (
    "event_key", "pending_intake", "ticket", "inbound_receipt", "recipient",
    "template_version", "rendered_subject", "rendered_body", "status",
)
_REQUEST_TYPE_LABELS = {"Faults": "Fault Report", SERVICE_REQUEST: SERVICE_REQUEST}
_ACK_SUBJECT = re.compile(
    r"^\s*(?:(?:re|fw|fwd)\s*:\s*)*(?:Telectro Ticket #[1-9][0-9]* — Request registered|EMAIL-03(?:\s*\||$))",
    re.IGNORECASE,
)


def is_acknowledgement_echo(subject):
    return bool(_ACK_SUBJECT.match(subject or ""))


def capture_acknowledgement(ticket, pending, receipt, recipient, ticket_type):
    """Insert one immutable Held event after the caller establishes promotion."""
    ticket = _canonical_ticket_identity(ticket)
    if not ticket or not re.fullmatch(r"[1-9][0-9]*", ticket):
        raise ValueError("EMAIL-03 requires a positive decimal Ticket reference.")
    request_type = _REQUEST_TYPE_LABELS[ticket_type]
    event = hashlib.sha256(f"EMAIL-03:{ticket}".encode()).hexdigest()
    identity = {
        "event_key": event,
        "pending_intake": pending,
        "ticket": ticket,
        "inbound_receipt": receipt,
        "recipient": recipient,
        "template_version": TEMPLATE_VERSION,
        "rendered_subject": f"Telectro Ticket #{ticket} — Request registered",
        "rendered_body": (
            "Thank you for contacting Telectro.\n\n"
            "Your request has been registered successfully.\n\n"
            f"Ticket reference: #{ticket}\n\n"
            f"Request Type: {request_type}\n\n"
            "Your request is available to our technical team for investigation.\n\n"
            "Kind regards,\n\n"
            "Telectro Helpdesk"
        ),
        "status": "Held",
    }

    def verify(existing):
        if not existing or any(existing.get(key) != value for key, value in identity.items()):
            raise ValueError("Existing EMAIL-03 intent has conflicting identity or content.")
        return event

    if frappe.db.exists(INTENT_DOCTYPE, event):
        return verify(frappe.db.get_value(INTENT_DOCTYPE, event, IMMUTABLE_FIELDS, as_dict=True, for_update=True))
    try:
        frappe.get_doc({"doctype": INTENT_DOCTYPE, **identity}).insert(ignore_permissions=True)
    except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
        existing = frappe.db.get_value(INTENT_DOCTYPE, event, IMMUTABLE_FIELDS, as_dict=True, for_update=True)
        if not existing:
            raise
        return verify(existing)
    return event

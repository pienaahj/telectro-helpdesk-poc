"""Project accepted managed submission evidence inside authorized Ticket views."""

import frappe

from telephony.customer_communication_privacy import get_current_actor_access
from telephony.email_intake_receipts import RECEIPT
from telephony.managed_ticket_access import _has_managed_working_scope
from telephony.managed_ticket_promotion import promoted_pending
from telephony.pending_email_replies import PENDING_INTAKE, prior_payload

_FIELDS = {
    "description": "Description",
    "business_impact": "Business impact",
    "location": "Site or location",
    "equipment": "Affected equipment or service",
    "required_by": "Required by",
    "contact_person": "Contact person",
    "contact_number": "Contact number",
    "additional_information": "Additional information",
}


def _authorized_communications(pending):
    candidates = set(frappe.get_all(RECEIPT, filters={
        "pending_intake": pending.name,
        "disposition": ["in", ["Submission", "Authorized Reply"]],
    }, pluck="communication"))
    if pending.original_communication:
        candidates.add(pending.original_communication)
    if not candidates:
        return []
    return frappe.get_all("Communication", filters={
        "name": ["in", sorted(candidates)], "reference_doctype": PENDING_INTAKE,
        "reference_name": pending.name, "sent_or_received": "Received",
    }, pluck="name")


def submission_evidence(ticket_name):
    """Expose only safe fields and File identities to an authorized internal user."""
    access = get_current_actor_access(ticket_name)
    if access["actor_kind"] != "internal" or not access["ticket_read_allowed"]:
        return None
    pending_name = promoted_pending(ticket_name)
    if not pending_name:
        return None
    # Submission evidence retains the working scope even when Ticket read is broader.
    ticket = frappe.get_doc("HD Ticket", ticket_name)
    if not _has_managed_working_scope(ticket, frappe.session.user):
        return None
    pending = frappe.get_doc(PENDING_INTAKE, pending_name)
    result = prior_payload(pending)
    accepted = result.get("accepted_values") or {}
    communications = _authorized_communications(pending)
    files = frappe.get_all("File", filters={
        "attached_to_doctype": "Communication",
        "attached_to_name": ["in", communications],
        "is_private": 1,
    }, fields=["name as file_id", "file_name"], order_by="creation asc, name asc") if communications else []
    return {
        "fields": [{"label": label, "value": accepted[field]}
                   for field, label in _FIELDS.items() if isinstance(accepted.get(field), str) and accepted[field]],
        "attachments": files,
    }


@frappe.whitelist(methods=["GET"])
def download_submission_attachment(ticket_name: str, file_id: str):
    evidence = submission_evidence(ticket_name)
    if not evidence or not any(file.file_id == file_id for file in evidence["attachments"]):
        frappe.throw("Not permitted to download this submission attachment.", frappe.PermissionError)
    attachment = frappe.get_doc("File", file_id)
    frappe.local.response.filename = attachment.file_name
    frappe.local.response.filecontent = attachment.get_content()
    frappe.local.response.type = "download"

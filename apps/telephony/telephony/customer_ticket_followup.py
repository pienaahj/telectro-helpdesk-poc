"""Controlled Customer follow-up and upload entry points for Portal Tickets."""

from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
from mimetypes import guess_type
from pathlib import Path
from uuid import UUID

import frappe
from frappe import _
from frappe.core.api.file import get_max_file_size
from frappe.handler import ALLOWED_MIMETYPES
from frappe.utils import escape_html, strip_html

from telephony.authority_state import _authority_root, _authority_savepoint, _require_root
from telephony.ticket_intake_method import customer_portal_identity


_OPEN = "Open"
_ALLOWED_STATUSES = {_OPEN, "Replied", "Resolved"}
_ACTIVE = ContextVar("telectro_customer_followup", default=None)
_SLA_FIELDS = ("resolution_date", "resolution_time", "resolution_by", "sla_status")


class FollowupSubmissionConflict(frappe.ValidationError):
    http_status_code = 409


@dataclass
class _Followup:
    ticket: object
    actor: str
    message_id: str
    reopening: bool
    communication: object = None


def _linked_customer(ticket, user, *, for_update):
    identity = customer_portal_identity(user, for_update=for_update)
    if (
        ticket.customer != identity["customer"]
        or ticket.custom_customer != identity["custom_customer"]
    ):
        raise frappe.PermissionError(_("Customer follow-up is unavailable for this Ticket."))
    return identity


def _authorize(ticket, *, for_update):
    actor = frappe.session.user
    if (
        actor in (None, "", "Guest")
        or ticket.custom_intake_method != "Portal"
        or not ticket.raised_by
    ):
        raise frappe.PermissionError(_("Customer follow-up is unavailable for this Ticket."))

    identities = {
        user: _linked_customer(ticket, user, for_update=for_update)
        for user in sorted({actor, ticket.raised_by})
    }
    if ticket.contact and ticket.contact != identities[ticket.raised_by]["contact"]:
        raise frappe.PermissionError(_("Customer follow-up is unavailable for this Ticket."))
    if not (ticket.has_permission("read") and ticket.has_permission("write")):
        raise frappe.PermissionError(_("Customer follow-up is unavailable for this Ticket."))


def _status_allows_followup(ticket):
    return (
        ticket.status in _ALLOWED_STATUSES
        and not (ticket.feedback or ticket.feedback_rating)
    )


def customer_followup_availability(ticket):
    """Return null for legacy Tickets and a server-side capability for Portal."""
    if ticket.custom_intake_method != "Portal":
        return None
    if not _status_allows_followup(ticket):
        return False

    previous = frappe.flags.mute_messages
    frappe.flags.mute_messages = True
    try:
        _authorize(ticket, for_update=False)
    except frappe.PermissionError:
        return False
    finally:
        frappe.flags.mute_messages = previous
    return True


def _locked_ticket(ticket_name):
    _require_root()
    ticket = frappe.get_doc("HD Ticket", str(ticket_name), for_update=True)
    _authorize(ticket, for_update=True)
    return ticket


def _check_status(ticket):
    if not _status_allows_followup(ticket):
        raise frappe.ValidationError(_("Follow-up is unavailable for this Ticket status or rating."))


def _validate_content(filename, content):
    if not content or len(content) > get_max_file_size():
        raise frappe.ValidationError(_("The attachment is empty or exceeds the upload size limit."))
    if guess_type(filename)[0] not in ALLOWED_MIMETYPES:
        raise frappe.ValidationError(_("This attachment type is unsupported."))


def _read_private_content(file):
    url = file.file_url or ""
    base = "/private/files/"
    filename = url.removeprefix(base)
    if (
        not url.startswith(base) or not filename or filename in {".", ".."}
        or "/" in filename or "\\" in filename
    ):
        raise frappe.PermissionError(_("A private uploaded attachment is required."))
    path = Path(frappe.get_site_path("private", "files", filename))
    if path.is_symlink():
        raise frappe.PermissionError(_("A private uploaded attachment is required."))
    try:
        with path.open("rb") as stream:
            return stream.read(get_max_file_size() + 1)
    except OSError:
        raise frappe.ValidationError(_("The uploaded attachment is unavailable.")) from None


def _upload_receipt(file, content):
    # Reuse the configured site secret without creating or changing site config.
    secret = frappe.conf.get("encryption_key")
    if not secret:
        raise frappe.ValidationError(_("Customer attachment signing is unavailable."))
    payload = json.dumps([
        "telectro-portal-followup-upload-v1", file.name, file.owner,
        file.attached_to_doctype, str(file.attached_to_name), file.file_name,
        file.file_url, sha256(content).hexdigest(),
    ], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(secret.encode(), payload.encode(), sha256).hexdigest()


@frappe.whitelist(methods=["POST"])
def upload_customer_followup_attachment():
    """Trusted bytes-only hook of Frappe's existing multipart uploader."""
    content = getattr(frappe.local, "uploaded_file", None)
    filename = getattr(frappe.local, "uploaded_filename", None)
    if (
        not isinstance(content, bytes) or not filename
        or getattr(frappe.local, "uploaded_file_url", None)
        or frappe.form_dict.get("library_file_name")
        or frappe.form_dict.get("doctype") != "HD Ticket"
        or not frappe.form_dict.get("docname")
    ):
        raise frappe.PermissionError(_("Upload a local file for this Ticket."))

    filename = Path(filename).name
    _validate_content(filename, content)
    with _authority_root():
        ticket = _locked_ticket(frappe.form_dict.docname)
        _check_status(ticket)
        file = frappe.get_doc({
            "doctype": "File", "attached_to_doctype": "HD Ticket",
            "attached_to_name": ticket.name, "is_private": 1,
            "file_name": filename, "content": content,
        }).insert()
        persisted_bytes = _read_private_content(file)
        if persisted_bytes != content:
            raise frappe.ValidationError(_("The stored attachment does not match the upload."))
        _require_root()
        return {
            "name": file.name, "file_name": file.file_name, "file_type": file.file_type,
            "file_url": file.file_url, "followup_receipt": _upload_receipt(file, persisted_bytes),
        }


def _attachment_receipts(attachments):
    entries = frappe.parse_json(attachments) if isinstance(attachments, str) else attachments
    if entries is None:
        return {}
    if not isinstance(entries, list):
        raise frappe.ValidationError(_("Attachment references must be a list."))

    receipts = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise frappe.PermissionError(_("An approved attachment upload is required."))
        name, receipt = entry.get("name"), entry.get("followup_receipt")
        if (
            not isinstance(name, str) or not name or not isinstance(receipt, str)
            or len(receipt) != 64 or not receipt.isascii()
        ):
            raise frappe.PermissionError(_("An approved attachment upload is required."))
        if name in receipts:
            raise frappe.ValidationError(_("An attachment was selected more than once."))
        receipts[name] = receipt
    return receipts


def _validated_attachments(ticket, receipts):
    for name in sorted(receipts):
        file = frappe.get_doc("File", name, for_update=True)
        if (
            not file.is_private or file.is_folder or file.owner != frappe.session.user
            or file.attached_to_doctype != "HD Ticket"
            or str(file.attached_to_name) != str(ticket.name)
        ):
            raise frappe.PermissionError(_("The attachment does not belong to this follow-up."))

        content = _read_private_content(file)
        _validate_content(file.file_name, content)
        if not hmac.compare_digest(_upload_receipt(file, content), receipts[name]):
            raise frappe.PermissionError(_("The attachment does not match the authorized upload."))
    return [{"name": name} for name in receipts]


def active_followup(ticket):
    """Match only the locked document passed to native follow-up."""
    state = _ACTIVE.get()
    return state is not None and state.ticket is ticket and state.actor == frappe.session.user


def active_reopening(ticket):
    return active_followup(ticket) and _ACTIVE.get().reopening


def is_followup_communication(doc):
    state = _ACTIVE.get()
    return state is not None and state.communication is doc


def classify_followup_communication(doc):
    state = _ACTIVE.get()
    if state is None or doc.get("sent_or_received") != "Received":
        return False
    valid = (
        state.communication is None
        and doc.get("communication_type") == "Communication"
        and doc.get("communication_medium") == "Email"
        and doc.get("reference_doctype") == "HD Ticket"
        and str(doc.get("reference_name")) == str(state.ticket.name)
        and doc.get("sender") == state.actor == frappe.session.user
        and not any(doc.get(field) for field in (
            "recipients", "cc", "bcc", "in_reply_to", "email_account", "message_id",
        ))
    )
    if not valid:
        raise frappe.PermissionError(_("Invalid Customer follow-up Communication."))
    _require_root()
    doc.custom_telectro_audience = "Customer"
    doc.message_id = state.message_id
    state.communication = doc
    return True


def _submission_prefix(ticket, actor, submission_id):
    try:
        submission = UUID(str(submission_id))
    except ValueError:
        raise frappe.ValidationError(_("A valid follow-up submission ID is required.")) from None
    parts = json.dumps([str(ticket), actor, submission.hex], separators=(",", ":"))
    return f"portal-followup-{sha256(parts.encode()).hexdigest()}"


def _submission_message_id(prefix, message, receipts):
    # Bind the original HTML and selected upload identities before native
    # normalization or relinking. Editor-only attachment metadata is ignored.
    payload = json.dumps([message, sorted(receipts.items())], separators=(",", ":"))
    return f"{prefix}.v2.{sha256(payload.encode()).hexdigest()}@portal.invalid"


def _record_previous_sla(ticket, communication, snapshot):
    if not any(value not in (None, "") for value in snapshot.values()):
        return
    evidence = " | ".join(
        f"{field}: {snapshot[field]}" for field in _SLA_FIELDS if snapshot[field] not in (None, "")
    )
    ticket.add_comment(
        "Info",
        _("Customer reopened this Ticket ({0}). Previous SLA resolution: {1}").format(
            escape_html(communication), escape_html(evidence),
        ),
    )


def _verify_followup_write(state, files):
    if not state.communication or not state.communication.name:
        raise frappe.ValidationError(_("Customer follow-up was not recorded."))
    communication = frappe.get_doc("Communication", state.communication.name, for_update=True)
    if (
        communication.reference_doctype != "HD Ticket"
        or str(communication.reference_name) != str(state.ticket.name)
        or communication.custom_telectro_audience != "Customer"
        or communication.communication_type != "Communication"
        or communication.communication_medium != "Email"
        or communication.sent_or_received != "Received"
        or communication.sender != state.actor
        or communication.message_id != state.message_id
        or any(communication.get(field) for field in (
            "recipients", "cc", "bcc", "in_reply_to", "email_account",
        ))
    ):
        raise frappe.ValidationError(_("Customer follow-up changed during the write."))

    for entry in files:
        file = frappe.get_doc("File", entry["name"], for_update=True)
        if (
            not file.is_private or file.attached_to_doctype != "Communication"
            or file.attached_to_name != communication.name
            or not frappe.db.get_value("File", {
                "attached_to_doctype": "HD Ticket", "attached_to_name": state.ticket.name,
                "is_private": 1, "file_url": file.file_url,
            }, "name", for_update=True)
        ):
            raise frappe.ValidationError(_("Customer follow-up attachment was not linked correctly."))
    return communication.name


@frappe.whitelist(methods=["POST"])
def add_customer_followup(ticket_name, message, submission_id, attachments=None):
    """Acquire authority before Frappe loads or locks an HD Ticket document."""
    if not isinstance(message, str) or not strip_html(message).replace("\xa0", "").strip():
        raise frappe.ValidationError(_("Enter follow-up information before sending."))

    with _authority_root():
        ticket = _locked_ticket(ticket_name)
        _check_status(ticket)
        prefix = _submission_prefix(ticket.name, frappe.session.user, submission_id)
        receipts = _attachment_receipts(attachments)
        message_id = _submission_message_id(prefix, message, receipts)
        previous = frappe.db.get_value("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket.name,
            "message_id": ("like", f"{prefix}%"), "sender": frappe.session.user,
            "sent_or_received": "Received", "custom_telectro_audience": "Customer",
        }, ["name", "message_id"], as_dict=True, for_update=True)
        if previous:
            # A pre-fingerprint row cannot prove an exact retry either.
            if previous.message_id != message_id:
                raise FollowupSubmissionConflict(_(
                    "This submission ID already belongs to a saved follow-up. "
                    "Send your draft as a new follow-up."
                ))
            return {"communication": previous.name, "duplicate": True}

        with _authority_savepoint():
            return _write_followup(ticket, message, message_id, receipts)


def _historical_assignments(ticket, *, reopened):
    return frappe.db.get_values("ToDo", {
        "reference_type": "HD Ticket", "reference_name": ticket,
        "status": ("in", ["Closed", "Cancelled"]) if reopened else "Closed",
    }, "*", as_dict=True, for_update=True, order_by="name")


def _verify_historical_assignments(historical, *, reopened):
    if historical:
        current = frappe.db.get_values(
            "ToDo", {"name": ("in", [row.name for row in historical])},
            "*", as_dict=True, for_update=True, order_by="name",
        )
        changed = current != historical if reopened else (
            [row.name for row in current if row.status == "Closed"] != [row.name for row in historical]
        )
        if changed:
            raise frappe.ValidationError(_(
                "An assignment rule would reactivate a past assignment or change its history. "
                "Ask Telectro to review this Ticket."
            ))


def _write_followup(ticket, message, message_id, receipts):
    from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket

    from telephony.customer_followup_notifications import capture_followup_notifications
    from telephony.customer_reopening_assignment import prepare_reopening_assignment, restore_reopening_assignment
    from telephony.ticket_reopening_evidence import record_reopening, resolution_for_reopening

    files = _validated_attachments(ticket, receipts)
    reopened = ticket.status == "Resolved"
    snapshot = {field: ticket.get(field) for field in _SLA_FIELDS} if reopened else None
    resolution = resolution_for_reopening(ticket) if reopened else None
    if reopened:
        prepare_reopening_assignment(ticket)
    historical = _historical_assignments(ticket.name, reopened=reopened)

    state = _Followup(ticket, frappe.session.user, message_id, reopened)
    token = _ACTIVE.set(state)
    try:
        # Let native SLA processing observe the Open category during save.
        ticket.status_category = _OPEN
        HDTicket.create_communication_via_contact(ticket, message, files, new_ticket=False)
    finally:
        _ACTIVE.reset(token)

    _require_root()
    communication = _verify_followup_write(state, files)
    saved = frappe.get_doc("HD Ticket", ticket.name, for_update=True)
    if saved.status != _OPEN or saved.status_category != _OPEN:
        raise frappe.ValidationError(_("Customer follow-up could not leave the Ticket Open."))
    _verify_historical_assignments(historical, reopened=reopened)
    reopening = (
        record_reopening(saved, communication, state.actor, snapshot, resolution)
        if reopened else nullcontext()
    )
    with reopening as notification_evidence:
        if reopened:
            restore_reopening_assignment(saved, resolution)
            _record_previous_sla(saved, communication, snapshot)
        empty_pool = capture_followup_notifications(saved, communication, state.actor, reopened=reopened)
        if reopened:
            notification_evidence.empty_pool = empty_pool
    if reopened:
        _verify_historical_assignments(historical, reopened=True)
    _require_root()
    return {"communication": communication, "duplicate": False}

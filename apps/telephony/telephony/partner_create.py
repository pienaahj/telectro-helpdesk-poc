import frappe
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html import unescape
import base64
import mimetypes
from pathlib import Path

from telephony.partner_identity import (
    get_enabled_partner_names_for_user,
    resolve_partner_name_for_user,
    user_has_partner_ticket_membership,
)
from telephony.ticket_intake_method import ticket_creation


PARTNER_ROLE = "TELECTRO-POC Role - Partner"
PARTNER_CREATOR_ROLE = "TELECTRO-POC Role - Partner Creator"
SERVICE_REQUEST = "Service Request"

INTERNAL_ACCEPTANCE_REVIEW_ROLES = {
    "System Manager",
    "Pilot Admin",
    "TELECTRO-POC Ops Role",
    "TELECTRO-POC Coordinator Role",
    "TELECTRO-POC Role - Supervisor Governance",
    "TELECTRO-POC Role - Coordinator Ops",
}

PARTNER_DETAIL_FIELDS = [
    "name",
    "subject",
    "status",
    "priority",
    "ticket_type",
    "summary",
    "creation",
    "modified",
    "custom_customer",
    "custom_site_group",
    "custom_fault_category",
    "custom_fault_asset",
    "custom_site",
    "custom_ownership_model",
    "custom_request_type",
    "custom_due_date",
    "custom_service_area",
    "custom_severity",
    "custom_request_source",
    "custom_request_partner",
    "custom_fulfilment_party",
    "custom_fulfilment_partner",
    "custom_partner_acceptance_state",
    "custom_partner_accepted_on",
    "custom_partner_work_state",
    "custom_partner_work_completed",
]


def _get_location_display_name(location):
    location = str(location or "").strip()

    if not location:
        return ""

    if not frappe.db.exists("Location", location):
        return location

    location_name = frappe.db.get_value(
        "Location",
        location,
        "location_name",
    )

    return location_name or location


_COMMENT_TAG_RE = re.compile(r"<[^>]+>")

TICKET_EVIDENCE_MAX_BYTES = 10 * 1024 * 1024

TICKET_EVIDENCE_ALLOWED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".pdf",
    ".txt",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
}

TICKET_EVIDENCE_PREVIEW_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".pdf",
}

def _create_ticket_notification_alert(
    ticket_name: str,
    for_user: str,
    actor_user: str,
    action_text: str,
    email_intro: str,
    note: str | None = None,
    note_label: str = "Note",
):
    """
    Create a scoped in-app Notification Log alert for an HD Ticket.

    This helper intentionally creates Notification Log rows only.
    It does not change assignment, ToDo, routing, workflow state, or email
    delivery behaviour.
    """
    ticket_name = str(ticket_name or "").strip()
    for_user = str(for_user or "").strip()
    actor_user = str(actor_user or "").strip() or frappe.session.user
    action_text = str(action_text or "").strip()
    email_intro = str(email_intro or "").strip()
    note = str(note or "").strip()
    note_label = str(note_label or "Note").strip() or "Note"

    if not ticket_name or not for_user or not action_text:
        return None

    if for_user in ("Administrator", "Guest"):
        return None

    doc = frappe.get_doc("HD Ticket", ticket_name)

    subject = frappe.utils.escape_html(doc.get("subject") or ticket_name)
    ticket_label = frappe.utils.escape_html(ticket_name)
    actor_label = frappe.utils.escape_html(
        frappe.db.get_value("User", actor_user, "full_name") or actor_user
    )

    notification_subject = (
        f"<strong>{actor_label}</strong> {frappe.utils.escape_html(action_text)} "
        f"<strong>HD Ticket</strong> "
        f'<b class="subject-title">{subject}</b>'
    )

    email_content = (
        f"<p>{frappe.utils.escape_html(email_intro)} "
        f"<strong>HD Ticket {ticket_label}</strong>.</p>"
    )

    if note:
        email_content += (
            f"<p><strong>{frappe.utils.escape_html(note_label)}:</strong> "
            f"{frappe.utils.escape_html(note)}</p>"
        )

    notification = frappe.get_doc({
        "doctype": "Notification Log",
        "subject": notification_subject,
        "for_user": for_user,
        "type": "Alert",
        "document_type": "HD Ticket",
        "document_name": ticket_name,
        "email_content": email_content,
    })
    notification.insert(ignore_permissions=True)

    return notification.name

def _notify_partner_acceptance_rework_requested(
    ticket_name: str,
    notify_user: str,
    requested_by: str,
    note: str | None = None,
):
    return _create_ticket_notification_alert(
        ticket_name=ticket_name,
        for_user=notify_user,
        actor_user=requested_by,
        action_text="requested Partner acceptance rework for",
        email_intro="Partner acceptance rework was requested for",
        note=note,
        note_label="Reason",
    )

def _notify_partner_work_rework_requested(
    ticket_name: str,
    partner_user: str,
    requested_by: str,
    note: str | None = None,
):
    return _create_ticket_notification_alert(
        ticket_name=ticket_name,
        for_user=partner_user,
        actor_user=requested_by,
        action_text="requested Partner work rework for",
        email_intro="Telectro has requested Partner work rework for",
        note=note,
        note_label="Reason",
    )

def _notify_partner_work_completed(
    ticket_name: str,
    notify_user: str,
    submitted_by: str,
    note: str | None = None,
):
    return _create_ticket_notification_alert(
        ticket_name=ticket_name,
        for_user=notify_user,
        actor_user=submitted_by,
        action_text="completed Partner work for",
        email_intro="Partner work has been completed and is ready for Telectro review for",
        note=note,
        note_label="Note",
    )

def _notify_partner_acceptance_submitted(
    ticket_name: str,
    notify_user: str,
    submitted_by: str,
    note: str | None = None,
):
    return _create_ticket_notification_alert(
        ticket_name=ticket_name,
        for_user=notify_user,
        actor_user=submitted_by,
        action_text="submitted Partner acceptance for",
        email_intro="Partner acceptance has been submitted for",
        note=note,
        note_label="Note",
    )

def _first_assigned_user_from_doc(doc):
    raw_assign = doc.get("_assign")

    if not raw_assign:
        return ""

    try:
        parsed = frappe.parse_json(raw_assign) if isinstance(raw_assign, str) else raw_assign
    except Exception:
        parsed = []

    if not isinstance(parsed, list):
        return ""

    for value in parsed:
        user = str(value or "").strip()
        if user:
            return user

    return ""

def _notify_partner_acceptance_requested(
    ticket_name: str,
    partner_user: str,
    requested_by: str,
    note: str | None = None,
):
    return _create_ticket_notification_alert(
        ticket_name=ticket_name,
        for_user=partner_user,
        actor_user=requested_by,
        action_text="requested Partner acceptance for",
        email_intro="Telectro has requested Partner acceptance for",
        note=note,
        note_label="Note",
    )

def _assert_internal_ticket_attachment_access(ticket_name: str, user: str):
    if not user or user == "Guest":
        frappe.throw("Not permitted", frappe.PermissionError)

    if user == "Administrator":
        return

    roles = set(frappe.get_roles(user))

    allowed_roles = {
        "System Manager",
        "Pilot Admin",
        "TELECTRO-POC Role - Tech",
        "TELECTRO-POC Role - Supervisor Governance",
        "TELECTRO-POC Role - Coordinator Ops",
        "Agent",
        "Support Team",
    }

    if not roles & allowed_roles:
        frappe.throw("Not permitted", frappe.PermissionError)

    if not frappe.db.exists("HD Ticket", ticket_name):
        frappe.throw("Ticket not found")

    if not frappe.has_permission("HD Ticket", "read", ticket_name, user=user):
        frappe.throw("Not permitted", frappe.PermissionError)
        
        
def _format_partner_work_review_comment(outcome_label: str, note: str | None = None) -> str:
    parts = [f"Partner Work Review | Outcome: {outcome_label}"]

    note = (note or "").strip()
    if note:
        if note.lower().startswith("reason:"):
            note = note.split(":", 1)[1].strip()

        parts.append(f"Note: {note}")

    return " | ".join(parts)

def _format_partner_work_rework_comment(user: str, note: str) -> str:
    note = (note or "").strip()

    if note.lower().startswith("reason:"):
        note = note.split(":", 1)[1].strip()

    return f"Partner Work Rework Required | Reason: Telectro rework requested by {user}: {note}"

def _comment_to_text(content: str | None) -> str:
    text = content or ""
    text = _COMMENT_TAG_RE.sub("", text)
    return unescape(text).strip()

def _add_ticket_evidence_upload_comment(ticket_name: str, actor_label: str, file_name: str):
    try:
        ticket_name = (ticket_name or "").strip()
        actor_label = (actor_label or "").strip() or "User"
        file_name = (file_name or "").strip() or "uploaded file"

        if not ticket_name:
            return

        doc = frappe.get_doc("HD Ticket", ticket_name)
        doc.add_comment(
            "Comment",
            f"{actor_label} uploaded evidence: {file_name}",
        )
    except Exception:
        frappe.log_error(
            title="Ticket evidence upload comment failed",
            message=frappe.get_traceback(),
        )

def _extract_base64_file_content(filedata: str, content_type: str | None = None) -> tuple[bytes, str | None]:
    if not filedata:
        frappe.throw("File data is required")

    # Accept normal base64 or browser data URLs:
    # data:image/png;base64,....
    if "," in filedata and filedata.strip().lower().startswith("data:"):
        header, filedata = filedata.split(",", 1)
        if not content_type and ";" in header:
            content_type = header.split(":", 1)[1].split(";", 1)[0]

    try:
        content = base64.b64decode(filedata)
    except Exception:
        frappe.throw("Could not decode uploaded file")

    if not content:
        frappe.throw("Uploaded file is empty")

    return content, content_type


def _validate_ticket_evidence_upload(file_name: str, content: bytes) -> str:
    safe_name = Path(file_name or "").name.strip()

    if not safe_name:
        frappe.throw("Filename is required")

    suffix = Path(safe_name).suffix.lower()

    if not suffix:
        frappe.throw("Uploaded file must have a file extension")

    if suffix not in TICKET_EVIDENCE_ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(TICKET_EVIDENCE_ALLOWED_EXTENSIONS))
        frappe.throw(f"Unsupported evidence file type. Allowed types: {allowed}")

    if len(content) > TICKET_EVIDENCE_MAX_BYTES:
        frappe.throw("Uploaded file is too large. Maximum size is 10 MB.")

    return safe_name


def _create_private_ticket_evidence_file(
    ticket_name: str,
    file_name: str,
    filedata: str,
    actor_label: str,
    content_type: str | None = None,
):
    content, content_type = _extract_base64_file_content(filedata, content_type)
    safe_name = _validate_ticket_evidence_upload(file_name, content)

    file_doc = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": safe_name,
            "attached_to_doctype": "HD Ticket",
            "attached_to_name": ticket_name,
            "is_private": 1,
            "content": content,
        }
    )
    file_doc.insert(ignore_permissions=True)

    _add_ticket_evidence_upload_comment(
        ticket_name=ticket_name,
        actor_label=actor_label,
        file_name=file_doc.file_name,
    )

    return {
        "name": file_doc.name,
        "file_name": file_doc.file_name,
        "is_private": file_doc.is_private,
        "owner": file_doc.owner,
        "creation": file_doc.creation,
    }

def _get_latest_ticket_comment_text(ticket_name: str, startswith: str) -> str:
    rows = frappe.get_all(
        "Comment",
        filters={
            "reference_doctype": "HD Ticket",
            "reference_name": ticket_name,
            "comment_type": "Comment",
        },
        fields=["content", "creation"],
        order_by="creation desc",
        limit_page_length=20,
    )

    prefix = (startswith or "").strip()

    for row in rows:
        text = _comment_to_text(row.get("content"))
        if text.startswith(prefix):
            return text

    return ""


def get_partner_note_summary(ticket_name: str) -> dict:
    return {
        "latest_partner_acceptance_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner acceptance note by",
        ),
        "latest_partner_work_done_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner work done note by",
        ),
        "latest_partner_review_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Acceptance Review | Outcome:",
        ),
        "latest_partner_rework_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Acceptance Rework Required | Reason:",
        ),
        "latest_partner_work_rework_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Work Rework Required | Reason:",
        ),
        "latest_partner_work_review_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Work Review | Outcome:",
        ),
        "latest_partner_acceptance_request_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Acceptance Requested",
        ),
        "latest_partner_acceptance_request_note": _get_latest_ticket_comment_text(
            ticket_name,
            "Partner Acceptance Requested",
        ),
    }
    
def apply_partner_work_state(doc, method=None):
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    request_source = (doc.get("custom_request_source") or "").strip()
    current_state = (doc.get("custom_partner_work_state") or "").strip()

    is_telectro_to_partner = fulfilment_party == "Partner" and request_source != "Partner"

    if is_telectro_to_partner and not current_state:
        _set_if_field_exists(doc, "custom_partner_work_state", "Assigned to Partner")
        
def normalize_partner_train_fields(doc, method=None):
    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()

    is_partner_to_telectro = request_source == "Partner" and fulfilment_party != "Partner"
    is_telectro_to_partner = request_source != "Partner" and fulfilment_party == "Partner"

    if is_partner_to_telectro:
        _set_if_field_exists(doc, "custom_partner_work_state", "")
        _set_if_field_exists(doc, "custom_partner_work_completed", None)
        return

    if is_telectro_to_partner:
        _set_if_field_exists(doc, "custom_partner_acceptance_state", "")
        _set_if_field_exists(doc, "custom_partner_accepted_on", None)
        return

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "")
    _set_if_field_exists(doc, "custom_partner_accepted_on", None)
    _set_if_field_exists(doc, "custom_partner_work_state", "")
    _set_if_field_exists(doc, "custom_partner_work_completed", None)
        
def _canonicalize_ticket_assignments_for_doc(doc):
    _canonicalize_ticket_assignments(doc.name)
    
def _canonicalize_ticket_assignments(ticket_name: str):
    todos = frappe.get_all(
        "ToDo",
        filters={
            "reference_type": "HD Ticket",
            "reference_name": ticket_name,
            "status": "Open",
        },
        fields=["name", "allocated_to", "creation"],
        order_by="creation asc",
    )

    keep_by_user = {}
    duplicate_names = []

    for todo in todos:
        user = (todo.get("allocated_to") or "").strip()
        if not user:
            duplicate_names.append(todo["name"])
            continue

        if user not in keep_by_user:
            keep_by_user[user] = todo["name"]
        else:
            duplicate_names.append(todo["name"])

    for name in duplicate_names:
        todo = frappe.get_doc("ToDo", name)
        todo.status = "Closed"
        todo.save(ignore_permissions=True)

    cleaned_users = list(keep_by_user.keys())

    frappe.db.set_value(
        "HD Ticket",
        ticket_name,
        "_assign",
        frappe.as_json(cleaned_users),
        update_modified=False,
    )
    
def _format_partner_acceptance_request_comment(note: str | None = None) -> str:
    parts = ["Partner Acceptance Requested"]
    note = (note or "").strip()
    if note:
        parts.append(f"Note: {note}")
    return " | ".join(parts)

def _assert_internal_partner_acceptance_request_access(ticket_name: str, user: str):
    if not _is_internal_acceptance_reviewer(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    row = frappe.db.get_value(
        "HD Ticket",
        ticket_name,
        ["name", "custom_request_source", "custom_partner_acceptance_state", "status"],
        as_dict=True,
    )
    if not row:
        frappe.throw("Ticket not found")

    if row.custom_request_source != "Partner":
        frappe.throw("Not permitted", frappe.PermissionError)

    if row.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    current_state = (row.custom_partner_acceptance_state or "").strip()

    # Rework Required is intentionally allowed here:
    # Telectro has performed rework and is requesting Partner acceptance again.
    if current_state in {"Pending Partner Acceptance", "Accepted by Partner", "Reviewed by Telectro"}:
        frappe.throw("Partner acceptance has already been requested or processed")
        
def _close_open_todos_for_ticket(ticket_name: str):
    todo_names = frappe.get_all(
        "ToDo",
        filters={
            "reference_type": "HD Ticket",
            "reference_name": ticket_name,
            "status": "Open",
        },
        pluck="name",
    )

    for name in todo_names:
        frappe.db.set_value("ToDo", name, "status", "Cancelled", update_modified=False)


def _set_assign_list(doc, users: list[str]):
    cleaned = []
    seen = set()

    for user in users or []:
        user = (user or "").strip()
        if not user:
            continue
        if user in seen:
            continue
        seen.add(user)
        cleaned.append(user)

    doc.set("_assign", frappe.as_json(cleaned))
    
def _is_partner_creator(user: str) -> bool:
    if not user or user == "Guest":
        return False
    return PARTNER_CREATOR_ROLE in set(frappe.get_roles(user))


def _is_partner_user(user: str) -> bool:
    if not user or user == "Guest":
        return False
    roles = set(frappe.get_roles(user))
    return PARTNER_ROLE in roles or PARTNER_CREATOR_ROLE in roles

def _is_internal_acceptance_reviewer(user: str) -> bool:
    if not user or user == "Guest":
        return False
    roles = set(frappe.get_roles(user))
    return bool(roles & INTERNAL_ACCEPTANCE_REVIEW_ROLES)

def _assert_partner_ticket_access(ticket_name: str, user: str):
    if not _is_partner_user(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    user_roles = set(frappe.get_roles(user))

    row = frappe.db.get_value(
        "HD Ticket",
        ticket_name,
        ["name", "owner", "custom_request_source", "custom_fulfilment_party"],
        as_dict=True,
    )
    if not row:
        frappe.throw("Ticket not found")

    request_source = (row.custom_request_source or "").strip()
    fulfilment_party = (row.custom_fulfilment_party or "").strip()

    is_partner_origin = request_source == "Partner"
    is_partner_fulfilment = fulfilment_party == "Partner"

    if not (is_partner_origin or is_partner_fulfilment):
        frappe.throw("Not permitted", frappe.PermissionError)

    # Conservative rule for creator-only users:
    # if the user has only the Partner Creator role and not the broader Partner role,
    # they may only access tickets they own.
    if _is_partner_creator(user) and PARTNER_ROLE not in user_roles:
        if row.owner != user:
            frappe.throw("Not permitted", frappe.PermissionError)
        return

    # Full Partner capability is organisation-scoped.
    # The authenticated user must be an enabled member of at least one
    # enabled Partner organisation legitimately represented on the ticket.
    if not user_has_partner_ticket_membership(
        user,
        ticket_name,
    ):
        frappe.throw("Not permitted", frappe.PermissionError)

def _assert_internal_partner_acceptance_review_access(ticket_name: str, user: str):
    if not _is_internal_acceptance_reviewer(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    row = frappe.db.get_value(
        "HD Ticket",
        ticket_name,
        ["name", "custom_request_source", "custom_partner_acceptance_state", "status"],
        as_dict=True,
    )
    if not row:
        frappe.throw("Ticket not found")

    if row.custom_request_source != "Partner":
        frappe.throw("Not permitted", frappe.PermissionError)

    if row.custom_partner_acceptance_state != "Accepted by Partner":
        frappe.throw("Ticket is not awaiting Partner acceptance review")

    if row.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")


def _set_if_field_exists(doc, fieldname: str, value):
    if frappe.get_meta(doc.doctype).has_field(fieldname):
        doc.set(fieldname, value)


def _format_partner_acceptance_rework_comment(user: str, note: str) -> str:
    note = (note or "").strip()

    if note.lower().startswith("reason:"):
        note = note.split(":", 1)[1].strip()

    return f"Partner Acceptance Rework Required | Reason: Partner rework requested by {user}: {note}"

def _format_partner_acceptance_rework_comment(user: str, note: str) -> str:
    note = (note or "").strip()
    return f"Partner Acceptance Rework Required | Reason: Partner rework requested by {user}: {note}"

def _format_partner_acceptance_review_comment(outcome_label: str, note: str | None = None) -> str:
    parts = [f"Partner Acceptance Review | Outcome: {outcome_label}"]

    note = (note or "").strip()
    if note:
        if note.lower().startswith("reason:"):
            note = note.split(":", 1)[1].strip()

        parts.append(f"Note: {note}")

    return " | ".join(parts)


@dataclass
class _PartnerCreationAuthorization:
    user: str
    ticket: object
    active: bool = True
    consumed: bool = False


_partner_creation_authorization = ContextVar(
    "telectro_partner_ticket_creation",
    default=None,
)


@contextmanager
def _authorize_partner_ticket_creation(ticket):
    """Authorize exactly one dedicated Partner Ticket insert."""
    authorization = _PartnerCreationAuthorization(
        user=str(frappe.session.user or "").strip(),
        ticket=ticket,
    )
    token = _partner_creation_authorization.set(authorization)
    try:
        yield authorization
    finally:
        authorization.active = False
        authorization.ticket = None
        _partner_creation_authorization.reset(token)


def enforce_partner_creation_authorization(doc, method=None):
    """Deny Partner users every Ticket insertion path except the dedicated one."""
    user = str(frappe.session.user or "").strip()

    if user == "Administrator":
        return

    if not _is_partner_user(user):
        return

    authorization = _partner_creation_authorization.get()

    if (
        authorization is None
        or not authorization.active
        or authorization.consumed
        or authorization.user != user
        or authorization.ticket is not doc
    ):
        frappe.throw(
            "Partner users must create Tickets through the dedicated Partner workflow.",
            frappe.PermissionError,
        )

    authorization.consumed = True


def enforce_partner_create_v1(doc, method=None):
    user = frappe.session.user

    # Administrator may resolve to the Partner Creator role through
    # Frappe's privileged role membership. Administrator-created
    # internal tickets must not inherit Partner Creator defaults.
    if user == "Administrator":
        return

    if not _is_partner_creator(user):
        return

    if not doc.is_new():
        return

    doc.custom_request_source = "Partner"
    doc.custom_fulfilment_party = "Telectro"

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "")
    _set_if_field_exists(doc, "custom_partner_accepted_on", None)
    _set_if_field_exists(doc, "custom_partner_work_state", "")
    _set_if_field_exists(doc, "custom_partner_work_completed", None)

    if not doc.ticket_type and frappe.db.exists("HD Ticket Type", SERVICE_REQUEST):
        doc.ticket_type = SERVICE_REQUEST

    doc.agent_group = None
 
@frappe.whitelist()
def upload_internal_ticket_attachment(
    ticket_name: str,
    file_name: str,
    filedata: str,
    content_type: str | None = None,
):
    user = frappe.session.user
    _assert_internal_ticket_attachment_access(ticket_name, user)

    return _create_private_ticket_evidence_file(
        ticket_name=ticket_name,
        file_name=file_name,
        filedata=filedata,
        actor_label="Telectro",
        content_type=content_type,
    )

   
@frappe.whitelist()
def get_internal_ticket_attachments(ticket_name: str):
    user = frappe.session.user
    _assert_internal_ticket_attachment_access(ticket_name, user)

    rows = frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": "HD Ticket",
            "attached_to_name": ticket_name,
        },
        fields=[
            "name",
            "file_name",
            "is_private",
            "owner",
            "creation",
        ],
        order_by="creation desc",
    )

    return rows

@frappe.whitelist()
def download_internal_ticket_attachment(ticket_name: str, file_id: str):
    user = frappe.session.user
    _assert_internal_ticket_attachment_access(ticket_name, user)

    f = frappe.get_doc("File", file_id)

    if f.attached_to_doctype != "HD Ticket" or f.attached_to_name != ticket_name:
        frappe.throw("File is not attached to this ticket", frappe.PermissionError)

    content = f.get_content()

    frappe.local.response.filename = f.file_name
    frappe.local.response.filecontent = content
    frappe.local.response.type = "download"

@frappe.whitelist()
def request_partner_acceptance(ticket_name: str, note: str | None = None):
    ticket_name = str(ticket_name or "").strip()
    note = str(note or "").strip()

    user = frappe.session.user
    _assert_internal_partner_acceptance_request_access(ticket_name, user)

    doc = frappe.get_doc("HD Ticket", ticket_name)

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "Pending Partner Acceptance")

    doc.add_comment(
        "Comment",
        _format_partner_acceptance_request_comment(note),
    )

    doc.save(ignore_permissions=True)

    _notify_partner_acceptance_requested(
        ticket_name=doc.name,
        partner_user=doc.owner,
        requested_by=user,
        note=note,
    )

    _canonicalize_ticket_assignments(doc.name)
    doc.reload()

    return {
        "name": doc.name,
        "custom_partner_acceptance_state": doc.get("custom_partner_acceptance_state"),
    }
    
@frappe.whitelist()
def get_partner_request_context():
    """
    Return Partner organisation choices for the authenticated Partner Creator.

    The authenticated session determines the user. The client cannot request
    organisation memberships for another user.
    """
    user = frappe.session.user

    if not _is_partner_creator(user):
        frappe.throw(
            "Not permitted",
            frappe.PermissionError,
        )

    partner_names = get_enabled_partner_names_for_user(user)

    if not partner_names:
        frappe.throw(
            "Your user is not an enabled member of a Partner organisation.",
            frappe.PermissionError,
        )

    return {
        "partner_names": partner_names,
        "requires_selection": len(partner_names) > 1,
        "default_partner": (
            partner_names[0]
            if len(partner_names) == 1
            else None
        ),
    }


@frappe.whitelist()
def create_partner_ticket(
    custom_customer=None,
    custom_site_group=None,
    custom_fault_category=None,
    custom_fault_asset=None,
    custom_site=None,
    custom_ownership_model=None,
    subject=None,
    summary=None,
    custom_request_type=None,
    custom_due_date=None,
    ticket_type=None,
    custom_service_area=None,
    custom_severity=None,
    custom_request_partner=None,
):
    user = frappe.session.user
    if not _is_partner_creator(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    request_partner = resolve_partner_name_for_user(
        user,
        custom_request_partner,
    )

    if not summary and subject:
        summary = subject

    doc = frappe.new_doc("HD Ticket")
    doc.custom_customer = custom_customer
    doc.custom_site_group = custom_site_group
    doc.custom_fault_category = custom_fault_category
    doc.custom_fault_asset = custom_fault_asset
    doc.custom_site = custom_site
    doc.custom_ownership_model = custom_ownership_model
    doc.subject = subject
    doc.summary = summary
    doc.custom_request_type = custom_request_type
    doc.custom_due_date = custom_due_date
    doc.custom_service_area = custom_service_area
    doc.custom_severity = custom_severity

    doc.custom_request_source = "Partner"
    doc.custom_request_partner = request_partner
    doc.custom_fulfilment_party = "Telectro"
    doc.ticket_type = ticket_type or SERVICE_REQUEST

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "")
    _set_if_field_exists(doc, "custom_partner_accepted_on", None)
    _set_if_field_exists(doc, "custom_partner_work_state", "")
    _set_if_field_exists(doc, "custom_partner_work_completed", None)

    with ticket_creation("Manual", doc), _authorize_partner_ticket_creation(doc):
        doc.insert(ignore_permissions=True)
    return {"name": doc.name}


@frappe.whitelist()
def get_partner_ticket_detail(ticket_name: str):
    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    doc = frappe.get_doc("HD Ticket", ticket_name)

    detail = {
        field: doc.get(field)
        for field in PARTNER_DETAIL_FIELDS
    }

    detail.update(
        {
            "custom_site_group_display": _get_location_display_name(
                doc.get("custom_site_group")
            ),
            "custom_fault_asset_display": _get_location_display_name(
                doc.get("custom_fault_asset")
            ),
            "custom_site_display": _get_location_display_name(
                doc.get("custom_site")
            ),
        }
    )

    detail.update(get_partner_note_summary(ticket_name))

    return detail

@frappe.whitelist()
def get_partner_ticket_attachments(ticket_name: str):
    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    rows = frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": "HD Ticket",
            "attached_to_name": ticket_name,
        },
        fields=[
            "name",
            "file_name",
            "is_private",
            "owner",
            "creation",
        ],
        order_by="creation desc",
    )

    return rows

@frappe.whitelist()
def download_partner_ticket_attachment(ticket_name: str, file_id: str):
    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    f = frappe.get_doc("File", file_id)

    if f.attached_to_doctype != "HD Ticket" or f.attached_to_name != ticket_name:
        frappe.throw("File is not attached to this ticket", frappe.PermissionError)

    if not f.is_private:
        frappe.throw("Only private ticket attachments are supported here")

    content = f.get_content()

    frappe.local.response.filename = f.file_name
    frappe.local.response.filecontent = content
    frappe.local.response.type = "download"

@frappe.whitelist()
def upload_partner_ticket_attachment(
    ticket_name: str,
    file_name: str,
    filedata: str,
    content_type: str | None = None,
):
    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    return _create_private_ticket_evidence_file(
        ticket_name=ticket_name,
        file_name=file_name,
        filedata=filedata,
        actor_label="Partner",
        content_type=content_type,
    )

@frappe.whitelist()
def submit_partner_completion_note(ticket_name: str, note: str, completed_on: str | None = None):
    ticket_name = str(ticket_name or "").strip()
    note = str(note or "").strip()
    completed_on = str(completed_on or "").strip()

    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    if not note:
        frappe.throw("Acceptance note is required")

    doc = frappe.get_doc("HD Ticket", ticket_name)

    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    current_state = (doc.get("custom_partner_acceptance_state") or "").strip()

    if request_source != "Partner":
        frappe.throw("Partner acceptance can only be submitted for Partner-originated tickets")

    if fulfilment_party == "Partner":
        frappe.throw("Partner acceptance is not valid for Partner-fulfilment tickets")

    if doc.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    if current_state != "Pending Partner Acceptance":
        frappe.throw("Partner acceptance is not currently pending")

    notify_user = _first_assigned_user_from_doc(doc)

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "Accepted by Partner")
    if completed_on:
        _set_if_field_exists(doc, "custom_partner_accepted_on", completed_on)

    doc.add_comment(
        "Comment",
        f"Partner acceptance note by {user}:\n{note}",
    )

    doc.save(ignore_permissions=True)

    _notify_partner_acceptance_submitted(
        ticket_name=doc.name,
        notify_user=notify_user,
        submitted_by=user,
        note=note,
    )

    _canonicalize_ticket_assignments(doc.name)
    doc.reload()

    return {
        "name": doc.name,
        "custom_partner_acceptance_state": doc.get("custom_partner_acceptance_state"),
        "custom_partner_accepted_on": doc.get("custom_partner_accepted_on"),
    }

@frappe.whitelist()
def request_partner_acceptance_rework(ticket_name: str, note: str):
    ticket_name = str(ticket_name or "").strip()
    note = str(note or "").strip()

    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    if not note:
        frappe.throw("Rework reason is required")

    doc = frappe.get_doc("HD Ticket", ticket_name)
    
    notify_user = _first_assigned_user_from_doc(doc)

    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    current_state = (doc.get("custom_partner_acceptance_state") or "").strip()

    if request_source != "Partner":
        frappe.throw("Rework can only be requested for Partner-originated tickets")

    if fulfilment_party == "Partner":
        frappe.throw("Partner acceptance rework is not valid for Partner-fulfilment tickets")

    if doc.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    if current_state != "Pending Partner Acceptance":
        frappe.throw("Partner acceptance is not currently pending")

    _set_if_field_exists(doc, "custom_partner_acceptance_state", "Rework Required")

    doc.add_comment(
        "Comment",
        _format_partner_acceptance_rework_comment(user, note),
    )

    doc.save(ignore_permissions=True)
    
    _notify_partner_acceptance_rework_requested(
        ticket_name=doc.name,
        notify_user=notify_user,
        requested_by=user,
        note=note,
    )
    _canonicalize_ticket_assignments(doc.name)
    doc.reload()

    return {
        "name": doc.name,
        "status": doc.status,
        "custom_partner_acceptance_state": doc.get("custom_partner_acceptance_state"),
        "_assign": doc.get("_assign"),
    }

@frappe.whitelist()
def review_partner_acceptance(ticket_name: str, outcome: str, note: str | None = None):
    user = frappe.session.user
    _assert_internal_partner_acceptance_review_access(ticket_name, user)

    allowed = {
        "review_only": "Review only",
        "resolve": "Resolved",
        "close": "Closed",
    }
    outcome = (outcome or "").strip()

    if outcome not in allowed:
        frappe.throw("Invalid review outcome")

    doc = frappe.get_doc("HD Ticket", ticket_name)

    if outcome == "resolve":
        _set_if_field_exists(doc, "custom_partner_acceptance_state", "Reviewed by Telectro")
        doc.status = "Resolved"

    elif outcome == "close":
        _set_if_field_exists(doc, "custom_partner_acceptance_state", "Reviewed by Telectro")
        doc.status = "Closed"

    elif outcome == "review_only":
        pass

    doc.add_comment(
        "Comment",
        _format_partner_acceptance_review_comment(allowed[outcome], note),
    )

    doc.save(ignore_permissions=True)

    if outcome in {"resolve", "close"}:
        _close_open_todos_for_ticket(doc.name)
        frappe.db.set_value("HD Ticket", doc.name, "_assign", "[]", update_modified=False)
        doc.reload()

    elif outcome == "review_only":
        _canonicalize_ticket_assignments(doc.name)
        doc.reload()

    return {
        "name": doc.name,
        "status": doc.status,
        "custom_partner_acceptance_state": doc.get("custom_partner_acceptance_state"),
        "_assign": doc.get("_assign"),
    }
    
@frappe.whitelist()
def submit_partner_work_done_note(ticket_name: str, note: str, completed_on: str | None = None):
    ticket_name = str(ticket_name or "").strip()
    note = str(note or "").strip()
    completed_on = str(completed_on or "").strip()

    user = frappe.session.user
    _assert_partner_ticket_access(ticket_name, user)

    if not note:
        frappe.throw("Work done note is required")

    doc = frappe.get_doc("HD Ticket", ticket_name)
    
    notify_user = str(doc.owner or "").strip()

    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    work_state = (doc.get("custom_partner_work_state") or "").strip()

    if request_source == "Partner":
        frappe.throw("Work done can only be submitted for Telectro-assigned Partner tickets")

    if fulfilment_party != "Partner":
        frappe.throw("Ticket is not assigned to Partner fulfilment")

    if doc.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    if work_state == "Work Completed by Partner":
        frappe.throw("Partner work has already been submitted")

    if work_state not in {"", "Assigned to Partner", "Rework Required"}:
        frappe.throw("Partner work cannot be submitted in the current state")

    _set_if_field_exists(doc, "custom_partner_work_state", "Work Completed by Partner")
    if completed_on:
        _set_if_field_exists(doc, "custom_partner_work_completed", completed_on)

    doc.add_comment(
        "Comment",
        f"Partner work done note by {user}:\n{note}",
    )

    doc.save(ignore_permissions=True)

    _notify_partner_work_completed(
        ticket_name=doc.name,
        notify_user=notify_user,
        submitted_by=user,
        note=note,
    )

    _canonicalize_ticket_assignments(doc.name)
    doc.reload()

    return {
        "name": doc.name,
        "status": doc.status,
        "custom_partner_work_state": doc.get("custom_partner_work_state"),
        "custom_partner_work_completed": doc.get("custom_partner_work_completed"),
    }
    
@frappe.whitelist()
def request_partner_work_rework(ticket_name: str, note: str):
    user = frappe.session.user

    if not _is_internal_acceptance_reviewer(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    note = (note or "").strip()
    if not note:
        frappe.throw("Rework reason is required")

    doc = frappe.get_doc("HD Ticket", ticket_name)

    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    work_state = (doc.get("custom_partner_work_state") or "").strip()

    if request_source == "Partner":
        frappe.throw("Partner work rework is only valid for Telectro-assigned Partner tickets")

    if fulfilment_party != "Partner":
        frappe.throw("Ticket is not assigned to Partner fulfilment")

    if doc.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    if work_state != "Work Completed by Partner":
        frappe.throw("Partner work is not currently awaiting Telectro review")

    _set_if_field_exists(doc, "custom_partner_work_state", "Rework Required")
    _set_if_field_exists(doc, "custom_partner_work_completed", None)

    doc.add_comment(
        "Comment",
        _format_partner_work_rework_comment(user, note),
    )

    doc.save(ignore_permissions=True)
    _canonicalize_ticket_assignments(doc.name)
    doc.reload()

    return {
        "name": doc.name,
        "status": doc.status,
        "custom_partner_work_state": doc.get("custom_partner_work_state"),
        "_assign": doc.get("_assign"),
    }
    
@frappe.whitelist()
def review_partner_work_completion(ticket_name: str, outcome: str, note: str | None = None):
    user = frappe.session.user
    ticket_name = str(ticket_name or "").strip()
    outcome = str(outcome or "").strip()
    note = str(note or "").strip()

    if not _is_internal_acceptance_reviewer(user):
        frappe.throw("Not permitted", frappe.PermissionError)

    allowed = {
        "review_only": "Review only",
        "accept": "Reviewed by Telectro",
        "rework_required": "Rework Required",
        "resolve": "Resolved",
        "close": "Closed",
    }

    outcome = (outcome or "").strip()
    note = (note or "").strip()

    if outcome not in allowed:
        frappe.throw("Invalid Partner work review outcome")

    if outcome == "rework_required" and not note:
        frappe.throw("A rework reason is required")

    doc = frappe.get_doc("HD Ticket", ticket_name)
    
    partner_user = _first_assigned_user_from_doc(doc)

    request_source = (doc.get("custom_request_source") or "").strip()
    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    work_state = (doc.get("custom_partner_work_state") or "").strip()

    if request_source == "Partner":
        frappe.throw("Partner work review is only valid for Telectro-assigned Partner tickets")

    if fulfilment_party != "Partner":
        frappe.throw("Ticket is not assigned to Partner fulfilment")

    if doc.status in ("Resolved", "Closed", "Archived"):
        frappe.throw("Ticket is already in a terminal status")

    if outcome in {"review_only", "accept", "rework_required"}:
        if work_state != "Work Completed by Partner":
            frappe.throw("Partner work is not currently awaiting Telectro review")

    elif outcome in {"resolve", "close"}:
        if work_state not in {"Work Completed by Partner", "Reviewed by Telectro"}:
            frappe.throw("Partner work is not ready to resolve or close")

    if outcome == "rework_required":
        _set_if_field_exists(doc, "custom_partner_work_state", "Rework Required")
        _set_if_field_exists(doc, "custom_partner_work_completed", None)

        doc.add_comment(
            "Comment",
            _format_partner_work_rework_comment(user, note),
        )

    elif outcome == "accept":
        _set_if_field_exists(doc, "custom_partner_work_state", "Reviewed by Telectro")

        doc.add_comment(
            "Comment",
            _format_partner_work_review_comment(allowed[outcome], note),
        )

    elif outcome == "resolve":
        _set_if_field_exists(doc, "custom_partner_work_state", "Reviewed by Telectro")
        doc.status = "Resolved"

        doc.add_comment(
            "Comment",
            _format_partner_work_review_comment(allowed[outcome], note),
        )

    elif outcome == "close":
        _set_if_field_exists(doc, "custom_partner_work_state", "Reviewed by Telectro")
        doc.status = "Closed"

        doc.add_comment(
            "Comment",
            _format_partner_work_review_comment(allowed[outcome], note),
        )

    elif outcome == "review_only":
        doc.add_comment(
            "Comment",
            _format_partner_work_review_comment(allowed[outcome], note),
        )

    doc.save(ignore_permissions=True)
    
    if outcome == "rework_required":
        _notify_partner_work_rework_requested(
            ticket_name=doc.name,
            partner_user=partner_user,
            requested_by=user,
            note=note,
        )

    if outcome in {"resolve", "close"}:
        _close_open_todos_for_ticket(doc.name)
        frappe.db.set_value("HD Ticket", doc.name, "_assign", "[]", update_modified=False)
        doc.reload()

    elif outcome == "accept":
        # Partner work has been accepted, so it should no longer sit in the Partner queue.
        _close_open_todos_for_ticket(doc.name)
        frappe.db.set_value("HD Ticket", doc.name, "_assign", "[]", update_modified=False)
        doc.reload()

    elif outcome in {"review_only", "rework_required"}:
        _canonicalize_ticket_assignments(doc.name)
        doc.reload()

    return {
        "name": doc.name,
        "status": doc.status,
        "custom_partner_work_state": doc.get("custom_partner_work_state"),
        "_assign": doc.get("_assign"),
    }
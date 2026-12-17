import frappe
from frappe import _
from frappe.utils import now_datetime
from frappe.utils.data import escape_html
from telephony import ticket_portal_correspondence as portal_correspondence
from telephony.authority_state import _authority_root
from telephony.customer_communication_privacy import (
    require_customer_update_authority,
    customer_outbound_communication_scope,
    customer_portal_communication_scope,
    current_roles,
)

_INTERNAL_RESOLUTION_ROLES = {
    "System Manager",
    "TELECTRO-POC Role - Tech",
    "TELECTRO-POC Role - Coordinator Ops",
    "TELECTRO-POC Role - Supervisor Governance",
    "Agent",
}

def _resolve_customer_message_recipient(doc, customer_recipient=None):
    """Resolve the recipient without changing the ticket requester."""

    recipient = str(customer_recipient or "").strip()
    raised_by = str(doc.get("raised_by") or "").strip()

    portal_initiated = (
        bool(doc.get("via_customer_portal"))
        or str(doc.get("custom_request_source") or "").strip()
        == "Customer"
    )

    if portal_initiated:
        if recipient and recipient != raised_by:
            frappe.throw(
                _("Portal ticket recipient must match its requester."),
                frappe.PermissionError,
            )
        return raised_by

    if not recipient:
        frappe.throw(
            _("Select a Customer recipient for this internal ticket."),
            frappe.PermissionError,
        )

    return recipient



@frappe.whitelist()
def get_customer_recipient_options(ticket_name: str):
    """List only eligible Customer users for an authorised internal ticket."""

    from helpdesk.utils import get_customer
    from telephony.customer_communication_privacy import (
        classify_actor_roles,
        get_current_actor_access,
    )
    from telephony.telectro_ticket_edit_guard import (
        validate_ticket_assignment_rights,
    )

    ticket_name = str(ticket_name or "").strip()
    if not ticket_name:
        frappe.throw(
            _("Ticket is required."),
            frappe.PermissionError,
        )

    _require_internal_resolution_access()

    access = get_current_actor_access(ticket_name)

    if not (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
        and frappe.has_permission(
            "HD Ticket", "write", doc=ticket_name
        )
    ):
        frappe.throw(
            _("Internal ticket read and write access is required."),
            frappe.PermissionError,
        )

    doc = frappe.get_doc("HD Ticket", ticket_name)
    validate_ticket_assignment_rights(doc)

    if not _is_customer_ticket(doc):
        frappe.throw(
            _("This action requires a Customer ticket."),
            frappe.PermissionError,
        )

    if (
        doc.get("via_customer_portal")
        or str(doc.get("custom_request_source") or "").strip()
        == "Customer"
    ):
        return []

    hd_customer = str(doc.get("customer") or "").strip()

    if not hd_customer:
        frappe.throw(
            _("Ticket HD Customer is required."),
            frappe.PermissionError,
        )

    user_names = frappe.get_all(
        "Has Role",
        filters={
            "parenttype": "User",
            "role": "Customer",
        },
        pluck="parent",
        limit_page_length=0,
    )

    eligible = []

    for user_name in sorted(set(user_names)):
        if not frappe.db.get_value("User", user_name, "enabled"):
            continue

        linked = list(get_customer(user_name))
        actor_kind = classify_actor_roles(
            frappe.get_roles(user_name),
            linked_hd_customers=linked,
        )

        if (
            actor_kind == "customer"
            and len(linked) == 1
            and linked[0] == hd_customer
        ):
            eligible.append(user_name)

    return eligible

@frappe.whitelist(methods=["POST"])
def resolve_customer_ticket(
    ticket_name: str,
    resolution_note: str,
    completion_file: str | None = None,
    customer_recipient: str | None = None,
):
    """Resolve a Customer ticket with a deliberate Customer-visible update."""

    ticket_name = (ticket_name or "").strip()
    resolution_note = (resolution_note or "").strip()

    if not ticket_name:
        frappe.throw(_("Ticket is required"))

    if not resolution_note:
        frappe.throw(_("Customer-visible resolution update is required"))

    _require_internal_resolution_access()

    doc = frappe.get_doc("HD Ticket", ticket_name)

    if not _is_customer_ticket(doc):
        frappe.throw(_("This action is only available for Customer tickets"))

    if _is_portal_ticket(doc):
        return _resolve_portal_customer_ticket(
            doc,
            resolution_note,
            completion_file,
        )

    with _authority_root():
        doc = _lock_email_customer_ticket(ticket_name)
        current_status = (doc.get("status") or "").strip()
        if current_status in {"Resolved", "Closed"}:
            frappe.throw(_("This ticket is already resolved or closed"))

        comm_count_before = _count_ticket_communications(doc.name)
        comment_count_before = _count_ticket_comments(doc.name)

        completion_file_doc = None
        if completion_file:
            completion_file_doc = _get_completion_file(doc.name, completion_file)

        recipient = _resolve_customer_message_recipient(
            doc,
            customer_recipient,
        )

        require_customer_update_authority(
            doc.name,
            recipient,
        )

        doc.status = "Resolved"
        doc.resolution_details = resolution_note
        doc.save(ignore_permissions=True)

        comm = _create_customer_visible_resolution_communication(
            doc,
            resolution_note,
            recipient,
        )

        completion_file_link = None
        if completion_file_doc:
            completion_file_link = _attach_completion_file_to_customer_communication(
                communication_name=comm.name,
                file_doc=completion_file_doc,
            )

        audit_comment = _add_internal_resolution_audit_comment(
            doc.name,
            resolution_note,
            completion_file_link.name if completion_file_link else None,
        )

    frappe.db.commit()

    final_status = frappe.db.get_value("HD Ticket", doc.name, "status")

    return {
        "name": doc.name,
        "status": final_status,
        "communication": comm.name,
        "communications_before": comm_count_before,
        "communications_after": _count_ticket_communications(doc.name),
        "comment": audit_comment.name if audit_comment else None,
        "comments_before": comment_count_before,
        "comments_after": _count_ticket_comments(doc.name),
        "message": _("Customer ticket resolved"),
        "completion_file": completion_file_link.name if completion_file_link else None,
    }


@frappe.whitelist(methods=["POST"])
def add_customer_update(
    ticket_name: str,
    update_note: str,
    update_file: str | None = None,
    customer_recipient: str | None = None,
):
    """Add a Customer-visible update without resolving the Customer ticket."""

    ticket_name = (ticket_name or "").strip()
    update_note = (update_note or "").strip()
    update_file = (update_file or "").strip()

    if not ticket_name:
        frappe.throw(_("Ticket is required"))

    if not update_note:
        frappe.throw(_("Customer-visible update is required"))

    _require_internal_resolution_access()

    doc = frappe.get_doc("HD Ticket", ticket_name)

    if not _is_customer_ticket(doc):
        frappe.throw(_("This action is only available for Customer tickets"))

    if _is_portal_ticket(doc):
        return _add_portal_customer_update(doc, update_note, update_file)

    with _authority_root():
        doc = _lock_email_customer_ticket(ticket_name)

        current_status = (doc.get("status") or "").strip()
        if current_status in {"Closed", "Archived"}:
            frappe.throw(_("This ticket is closed or archived"))

        recipient = _resolve_customer_message_recipient(
            doc,
            customer_recipient,
        )

        require_customer_update_authority(
            doc.name,
            recipient,
        )

        update_file_doc = None
        if update_file:
            update_file_doc = _get_customer_visible_ticket_file(doc.name, update_file)

        comm_count_before = _count_ticket_communications(doc.name)
        comment_count_before = _count_ticket_comments(doc.name)

        comm = _create_customer_visible_update_communication(
            doc,
            update_note,
            recipient,
        )

        update_file_link = None
        if update_file_doc:
            update_file_link = _attach_file_to_customer_communication(
                communication_name=comm.name,
                file_doc=update_file_doc,
            )

        audit_comment = _add_internal_customer_update_audit_comment(
            doc.name,
            update_note,
            comm.name,
            update_file_link.name if update_file_link else None,
        )

    frappe.db.commit()

    return {
        "name": doc.name,
        "status": frappe.db.get_value("HD Ticket", doc.name, "status"),
        "communication": comm.name,
        "communications_before": comm_count_before,
        "communications_after": _count_ticket_communications(doc.name),
        "comment": audit_comment.name if audit_comment else None,
        "comments_before": comment_count_before,
        "comments_after": _count_ticket_comments(doc.name),
        "message": _("Customer update added"),
        "update_file": update_file_link.name if update_file_link else None,
    }
    
    
def _portal_publication_content(note: str) -> str:
    return (
        '<div class="ql-editor read-mode">'
        f"<p>{escape_html(note)}</p>"
        "</div>"
    )


def _create_customer_visible_portal_communication(doc, note: str):
    """Persist one Portal-visible Communication without any Email fields."""
    comm = frappe.get_doc(
        {
            "doctype": "Communication",
            "communication_type": "Communication",
            "communication_medium": "Other",
            "sent_or_received": "Sent",
            "email_status": "",
            "delivery_status": "",
            "sender": frappe.session.user,
            "subject": f"Re: {doc.get('subject') or doc.name} (#{doc.name})",
            "content": _portal_publication_content(note),
            "status": "Linked",
            "reference_doctype": "HD Ticket",
            "reference_name": doc.name,
            "communication_date": now_datetime(),
        }
    )

    comm.flags.skip_add_signature = True
    with customer_portal_communication_scope(comm, doc.name, frappe.session.user):
        comm.insert(ignore_permissions=True)

    return comm


def _portal_expected_revision(ticket_name: str) -> int:
    state = portal_correspondence.portal_correspondence_state(ticket_name)

    if state["exists"] and state["channel"] != "Portal":
        frappe.throw(
            _("An existing Email correspondence relationship cannot be converted to Portal."),
            frappe.PermissionError,
        )

    if state["exists"] and state["is_invalidated"]:
        frappe.throw(
            _("Portal correspondence is invalidated at revision {0}. Re-establish it before publishing.").format(
                state["revision"],
            ),
            frappe.ValidationError,
        )

    return state["revision"] if state["exists"] else 0


def _get_portal_customer_visible_file(ticket_name: str, file_ref: str):
    file_doc = _get_customer_visible_ticket_file(ticket_name, file_ref)
    if (
        file_doc.get("attached_to_doctype") != "HD Ticket"
        or str(file_doc.get("attached_to_name")) != str(ticket_name)
    ):
        frappe.throw(
            _("Portal attachments must already be attached to this ticket."),
            frappe.PermissionError,
        )
    return file_doc


def _add_portal_customer_update(doc, update_note: str, update_file: str | None):
    ticket_name = doc.name
    update_file = (update_file or "").strip()

    expected_revision = _portal_expected_revision(ticket_name)
    comm_count_before = _count_ticket_communications(ticket_name)
    comment_count_before = _count_ticket_comments(ticket_name)

    with portal_correspondence.portal_correspondence_scope(
        ticket_name,
        operation="establish",
        expected_revision=expected_revision,
    ) as context:
        locked = context["ticket"]
        current_status = (locked.get("status") or "").strip()
        if current_status in {"Closed", "Archived"}:
            frappe.throw(_("This ticket is closed or archived"))

        update_file_doc = None
        if update_file:
            update_file_doc = _get_portal_customer_visible_file(ticket_name, update_file)

        locked = portal_correspondence.require_current_portal_publication(context)
        comm = _create_customer_visible_portal_communication(locked, update_note)

        update_file_link = None
        if update_file_doc:
            update_file_link = _attach_file_to_customer_communication(
                communication_name=comm.name,
                file_doc=update_file_doc,
            )

        audit_comment = _add_internal_customer_update_audit_comment(
            ticket_name,
            update_note,
            comm.name,
            update_file_link.name if update_file_link else None,
        )

        portal_correspondence.require_current_portal_publication(context)

    return {
        "name": ticket_name,
        "status": frappe.db.get_value("HD Ticket", ticket_name, "status"),
        "communication": comm.name,
        "communications_before": comm_count_before,
        "communications_after": _count_ticket_communications(ticket_name),
        "comment": audit_comment.name if audit_comment else None,
        "comments_before": comment_count_before,
        "comments_after": _count_ticket_comments(ticket_name),
        "message": _("Customer update published to Portal."),
        "update_file": update_file_link.name if update_file_link else None,
        "channel": context["relationship"]["channel"],
        "correspondence_revision": context["relationship"]["revision"],
    }


def _resolve_portal_customer_ticket(doc, resolution_note: str, completion_file: str | None):
    ticket_name = doc.name

    expected_revision = _portal_expected_revision(ticket_name)
    comm_count_before = _count_ticket_communications(ticket_name)
    comment_count_before = _count_ticket_comments(ticket_name)

    with portal_correspondence.portal_correspondence_scope(
        ticket_name,
        operation="establish",
        expected_revision=expected_revision,
    ) as context:
        locked = context["ticket"]
        current_status = (locked.get("status") or "").strip()
        if current_status in {"Resolved", "Closed"}:
            frappe.throw(_("This ticket is already resolved or closed"))

        completion_file_doc = None
        if completion_file:
            completion_file_doc = _get_portal_customer_visible_file(ticket_name, completion_file)

        locked.status = "Resolved"
        locked.resolution_details = resolution_note
        locked.save(ignore_permissions=True)

        locked = portal_correspondence.require_current_portal_publication(context)
        if locked.status != "Resolved":
            frappe.throw(_("The Ticket did not remain resolved during Portal publication."))
        comm = _create_customer_visible_portal_communication(locked, resolution_note)

        completion_file_link = None
        if completion_file_doc:
            completion_file_link = _attach_completion_file_to_customer_communication(
                communication_name=comm.name,
                file_doc=completion_file_doc,
            )

        audit_comment = _add_internal_resolution_audit_comment(
            ticket_name,
            resolution_note,
            completion_file_link.name if completion_file_link else None,
        )

        if portal_correspondence.require_current_portal_publication(context).status != "Resolved":
            frappe.throw(_("The Ticket did not remain resolved during Portal publication."))

    return {
        "name": ticket_name,
        "status": "Resolved",
        "communication": comm.name,
        "communications_before": comm_count_before,
        "communications_after": _count_ticket_communications(ticket_name),
        "comment": audit_comment.name if audit_comment else None,
        "comments_before": comment_count_before,
        "comments_after": _count_ticket_comments(ticket_name),
        "message": _("Customer resolution published to Portal."),
        "completion_file": completion_file_link.name if completion_file_link else None,
        "channel": context["relationship"]["channel"],
        "correspondence_revision": context["relationship"]["revision"],
    }


def _attach_file_to_customer_communication(
    communication_name: str,
    file_doc,
):
    linked_file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": file_doc.file_name,
            "file_url": file_doc.file_url,
            "is_private": 1,
            "folder": file_doc.get("folder") or "Home/Attachments",
            "attached_to_doctype": "Communication",
            "attached_to_name": communication_name,
        }
    )
    linked_file.insert(ignore_permissions=True)

    return linked_file


def _attach_completion_file_to_customer_communication(
    communication_name: str,
    file_doc,
):
    return _attach_file_to_customer_communication(
        communication_name=communication_name,
        file_doc=file_doc,
    )


def _get_customer_visible_ticket_file(ticket_name: str, file_ref: str):
    file_ref = (file_ref or "").strip()
    if not file_ref:
        frappe.throw(_("Customer-visible attachment file is required"))

    file_name = None

    if frappe.db.exists("File", file_ref):
        file_name = file_ref

    if not file_name:
        file_name = frappe.db.get_value("File", {"file_url": file_ref}, "name")

    if not file_name:
        file_name = frappe.db.get_value(
            "File",
            {
                "file_name": file_ref,
                "attached_to_doctype": "HD Ticket",
                "attached_to_name": ticket_name,
            },
            "name",
        )

    if not file_name:
        frappe.throw(_("Customer-visible attachment file was not found"))

    file_doc = frappe.get_doc("File", file_name)

    attached_to_doctype = file_doc.get("attached_to_doctype")
    attached_to_name = file_doc.get("attached_to_name")

    if attached_to_doctype and attached_to_doctype != "HD Ticket":
        frappe.throw(_("Customer-visible attachment must be attached to this ticket first"))

    if attached_to_doctype == "HD Ticket" and str(attached_to_name) != str(ticket_name):
        frappe.throw(_("Customer-visible attachment must belong to the same ticket"))

    return file_doc


def _get_completion_file(ticket_name: str, completion_file: str):
    return _get_customer_visible_ticket_file(ticket_name, completion_file)



def _require_internal_resolution_access(*, for_update=False):
    user = frappe.session.user
    roles = current_roles(user, for_update=True) if for_update else set(frappe.get_roles(user))
    if not roles.intersection(_INTERNAL_RESOLUTION_ROLES):
        frappe.throw(_("You are not allowed to resolve Customer tickets"))


def _lock_email_customer_ticket(ticket_name):
    # Initial routing only chooses a path. Recheck it after the authority
    # root and Ticket locks are held, in the same order as Portal publication.
    doc = frappe.get_doc("HD Ticket", ticket_name, for_update=True)
    if not _is_customer_ticket(doc) or _is_portal_ticket(doc):
        frappe.throw(_("Ticket correspondence changed. Refresh and retry."))
    _require_internal_resolution_access(for_update=True)
    return doc


def _is_customer_ticket(doc) -> bool:
    if doc.get("via_customer_portal"):
        return True

    if (doc.get("custom_request_source") or "").strip() == "Customer":
        return True

    if doc.get("customer") and doc.get("raised_by"):
        return True

    return False


def _is_portal_ticket(doc) -> bool:
    """Positive server-controlled Portal provenance, never a client flag."""
    return (doc.get("custom_intake_method") or "").strip() == "Portal"

def _create_customer_visible_update_communication(
    doc,
    update_note: str,
    recipient: str,
):
    recipient = str(recipient or "").strip()
    if not recipient:
        frappe.throw(
            _("Customer recipient is required."),
            frappe.PermissionError,
        )

    subject = f"Re: {doc.get('subject') or doc.name} (#{doc.name})"
    content = (
        '<div class="ql-editor read-mode">'
        f"<p>{escape_html(update_note)}</p>"
        "</div>"
    )

    comm = frappe.get_doc(
        {
            "doctype": "Communication",
            "communication_type": "Communication",
            "communication_medium": "Email",
            "sent_or_received": "Sent",
            "email_status": "Open",
            "sender": frappe.session.user,
            "recipients": recipient,
            "subject": subject,
            "content": content,
            "status": "Linked",
            "reference_doctype": "HD Ticket",
            "reference_name": doc.name,
            "communication_date": now_datetime(),
        }
    )

    with customer_outbound_communication_scope(doc.name, recipient, document=comm):
        comm.insert(ignore_permissions=True)

    return comm


def _add_internal_customer_update_audit_comment(
    ticket_name: str,
    update_note: str,
    communication_name: str | None = None,
    update_file_name: str | None = None,
):
    doc = frappe.get_doc("HD Ticket", ticket_name)

    message = _(
        "Customer Ticket Update | Sent by {0} | Customer-visible update: {1}"
    ).format(frappe.session.user, update_note)

    if communication_name:
        message = _("{0} | Communication: {1}").format(
            message,
            communication_name,
        )

    if update_file_name:
        message = _("{0} | Customer-visible attachment shared: {1}").format(
            message,
            update_file_name,
        )

    return doc.add_comment("Comment", message)

def _create_customer_visible_resolution_communication(
    doc,
    resolution_note: str,
    recipient: str,
):
    recipient = str(recipient or "").strip()
    if not recipient:
        frappe.throw(
            _("Customer recipient is required."),
            frappe.PermissionError,
        )
    subject = f"Re: {doc.get('subject') or doc.name} (#{doc.name})"
    content = (
        '<div class="ql-editor read-mode">'
        f"<p>{escape_html(resolution_note)}</p>"
        "</div>"
    )
    comm = frappe.get_doc(
        {
            "doctype": "Communication",
            "communication_type": "Communication",
            "communication_medium": "Email",
            "sent_or_received": "Sent",
            "email_status": "Open",
            "sender": frappe.session.user,
            "recipients": recipient,
            "subject": subject,
            "content": content,
            "status": "Linked",
            "reference_doctype": "HD Ticket",
            "reference_name": doc.name,
            "communication_date": now_datetime(),
        }
    )
    with customer_outbound_communication_scope(doc.name, recipient, document=comm):
        comm.insert(ignore_permissions=True)

    return comm


def _add_internal_resolution_audit_comment(
    ticket_name: str,
    resolution_note: str,
    completion_file_name: str | None = None,
):
    doc = frappe.get_doc("HD Ticket", ticket_name)

    message = _(
        "Customer Ticket Resolution | Resolved by {0} | Customer-visible update: {1}"
    ).format(frappe.session.user, resolution_note)

    if completion_file_name:
        message = _("{0} | Completion evidence shared: {1}").format(
            message,
            completion_file_name,
        )

    return doc.add_comment("Comment", message)


def _count_ticket_communications(ticket_name: str) -> int:
    return frappe.db.count(
        "Communication",
        {
            "reference_doctype": "HD Ticket",
            "reference_name": ticket_name,
        },
    )


def _count_ticket_comments(ticket_name: str) -> int:
    return frappe.db.count(
        "Comment",
        {
            "reference_doctype": "HD Ticket",
            "reference_name": ticket_name,
            "comment_type": "Comment",
        },
    )
  
def _require_customer_ticket_access(doc):
    from telephony.customer_communication_privacy import (
        get_current_actor_access,
    )

    access = get_current_actor_access(doc.name)

    if not access["ticket_read_allowed"]:
        frappe.throw(
            _("You are not allowed to access this ticket"),
            frappe.PermissionError,
        )

    if access["actor_kind"] == "internal":
        return

    if (
        access["actor_kind"] == "customer"
        and access["is_ticket_customer"]
    ):
        return

    frappe.throw(
        _("You are not allowed to access this ticket"),
        frappe.PermissionError,
    )

def _get_customer_completion_evidence_file(
    ticket_name: str,
    file_url: str | None = None,
    file_id: str | None = None,
):
    # Customer evidence downloads must identify an exact File record.
    # Storage URLs are not unique File identifiers and must not be
    # used to resolve downloadable evidence.
    file_id = str(file_id or "").strip()

    if not file_id:
        frappe.throw(
            _("Customer evidence downloads require a File ID"),
            frappe.PermissionError,
        )

    file_name = frappe.db.get_value(
        "File",
        {
            "name": file_id,
            "attached_to_doctype": "Communication",
        },
        "name",
    )

    if not file_name:
        frappe.throw(_("Completion evidence file was not found"))

    file_doc = frappe.get_doc("File", file_name)

    communication_name = file_doc.get("attached_to_name")
    if not communication_name:
        frappe.throw(_("Completion evidence is not linked to a Customer update"))

    comm = frappe.get_doc("Communication", communication_name)

    if comm.get("reference_doctype") != "HD Ticket" or str(comm.get("reference_name")) != str(ticket_name):
        frappe.throw(_("Completion evidence does not belong to this ticket"))

    if (comm.get("sent_or_received") or "").strip() != "Sent":
        frappe.throw(_("Completion evidence is not Customer-facing"))

    if (comm.get("custom_telectro_audience") or "").strip() != "Customer":
        frappe.throw(
            _("Completion evidence is not authorised for Customer access"),
            frappe.PermissionError,
        )

    return file_doc
  
@frappe.whitelist()
def get_customer_portal_correspondence(ticket_name: str):
    """Return safe Portal correspondence state for the technician dialog."""
    ticket_name = (ticket_name or "").strip()
    if not ticket_name:
        frappe.throw(_("Ticket is required"))

    _require_internal_resolution_access()

    from telephony.customer_communication_privacy import get_current_actor_access

    access = get_current_actor_access(ticket_name)
    if not (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
        and frappe.has_permission("HD Ticket", "write", doc=ticket_name)
    ):
        frappe.throw(
            _("Internal ticket read and write access is required."),
            frappe.PermissionError,
        )

    doc = frappe.get_doc("HD Ticket", ticket_name)
    if not _is_portal_ticket(doc):
        frappe.throw(
            _("Portal correspondence is only available for Portal tickets."),
            frappe.PermissionError,
        )

    return portal_correspondence.portal_correspondence_state(ticket_name)


@frappe.whitelist(methods=["POST"])
def reestablish_customer_portal_correspondence(
    ticket_name: str,
    expected_revision: int,
):
    """Explicitly re-establish invalidated Portal correspondence."""
    ticket_name = (ticket_name or "").strip()
    if not ticket_name:
        frappe.throw(_("Ticket is required"))

    _require_internal_resolution_access()

    try:
        expected_revision = int(expected_revision)
    except (TypeError, ValueError):
        frappe.throw(_("A valid correspondence revision is required"))

    return portal_correspondence.reestablish_portal_correspondence(
        ticket_name,
        expected_revision=expected_revision,
    )


@frappe.whitelist()
def download_customer_completion_evidence(
    ticket_name: str,
    file_url: str | None = None,
    file_id: str | None = None,
):
    ticket_name = (ticket_name or "").strip()
    file_url = (file_url or "").strip()
    file_id = (file_id or "").strip()

    if not ticket_name:
        frappe.throw(_("Ticket is required"))

    # Customer downloads require an exact File record identifier.
    # Reject URL-only requests before ticket or File lookups.
    if not file_id:
        frappe.throw(
            _("Customer evidence downloads require a File ID"),
            frappe.PermissionError,
        )

    doc = frappe.get_doc("HD Ticket", ticket_name)

    if not _is_customer_ticket(doc):
        frappe.throw(_("This action is only available for Customer tickets"))

    _require_customer_ticket_access(doc)

    file_doc = _get_customer_completion_evidence_file(
        ticket_name=ticket_name,
        file_url=file_url,
        file_id=file_id,
    )

    content = file_doc.get_content()
    frappe.local.response.filename = file_doc.file_name
    frappe.local.response.filecontent = content
    frappe.local.response.type = "download"

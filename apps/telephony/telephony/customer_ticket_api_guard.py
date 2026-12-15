"""
Telectro Helpdesk ticket API read-containment guards.

Protect ticket-related Helpdesk endpoints that do not enforce
ticket-level read permissions before returning information.

Preserve upstream response formats for authorised users.
"""

from collections import defaultdict
from urllib.parse import urlencode

import frappe
from frappe import _

from helpdesk.helpdesk.doctype.hd_ticket import api as helpdesk_api


def _require_ticket_read(ticket):
    """Reject access unless the current user can read the ticket."""

    if not ticket or not frappe.has_permission(
        "HD Ticket",
        "read",
        doc=str(ticket),
    ):
        frappe.throw(
            _("Insufficient permission to read this ticket"),
            frappe.PermissionError,
        )


def _filter_readable_tickets(rows):
    """Retain only related tickets readable by the current user."""

    return [
        row
        for row in (rows or [])
        if row.get("name")
        and frappe.has_permission(
            "HD Ticket",
            "read",
            doc=str(row["name"]),
        )
    ]


def _customer_attachment_routes(ticket, activities, visible_names):
    from telephony.customer_ticket_followup import (
        FOLLOWUP_ATTACHMENT_COMMUNICATION_FIELDS,
        followup_attachment_ids,
    )

    parents = [row["name"] for row in activities.get("communications") or ()
               if row.get("name") in visible_names
               and any(isinstance(item, dict) and item.get("name") for item in row.get("attachments") or ())]
    if not parents:
        return {}

    communications = frappe.get_all("Communication", filters={
        "name": ("in", parents), "reference_doctype": "HD Ticket",
        "reference_name": str(ticket), "custom_telectro_audience": "Customer",
    }, fields=FOLLOWUP_ATTACHMENT_COMMUNICATION_FIELDS)
    files = defaultdict(list)
    for file in frappe.get_all("File", filters={
        "attached_to_doctype": "Communication", "attached_to_name": ("in", parents),
    }, fields=("name", "attached_to_doctype", "attached_to_name", "is_private", "is_folder", "file_url")):
        files[file.attached_to_name].append(file)

    is_portal = (
        any(row.sent_or_received == "Received" for row in communications)
        and frappe.db.get_value("HD Ticket", ticket, "custom_intake_method") == "Portal"
    )
    routes = {}
    for communication in communications:
        attached = files[communication.name]
        if communication.sent_or_received == "Sent":
            method = "telephony.customer_ticket_resolution.download_customer_completion_evidence"
            ids = (file.name for file in attached)
        elif is_portal and communication.sent_or_received == "Received":
            method = "telephony.customer_ticket_followup.download_customer_followup_attachment"
            ids = followup_attachment_ids(ticket, communication, attached)
        else:
            continue
        for name in ids:
            query = urlencode({"ticket_name": ticket, "file_id": name})
            routes[communication.name, name] = f"/api/method/{method}?{query}"
    return routes


@frappe.whitelist()
def get_ticket_activities(ticket: str):
    from telephony.customer_communication_privacy import (
        get_current_actor_access,
    )
    from telephony.customer_communication_projection import (
        project_customer_activities,
    )

    _require_ticket_read(ticket)

    access = get_current_actor_access(ticket)

    if (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
    ):
        from telephony.managed_ticket_evidence import submission_evidence

        activities = helpdesk_api.get_ticket_activities(ticket)
        evidence = submission_evidence(ticket)
        if evidence is not None:
            activities["managed_submission"] = evidence
        return activities

    if not (
        access["actor_kind"] == "customer"
        and access["ticket_read_allowed"]
        and access["is_ticket_customer"]
    ):
        frappe.throw(
            "Not permitted to view ticket activities.",
            frappe.PermissionError,
        )

    candidates = frappe.get_all(
        "Communication",
        filters={
            "reference_doctype": "HD Ticket",
            "reference_name": str(ticket),
            "custom_telectro_audience": "Customer",
        },
        pluck="name",
        limit_page_length=0,
    )

    # This endpoint has already verified the Customer actor,
    # organisation membership and HD Ticket read permission.
    #
    # Candidates are restricted to Communications saved against
    # this ticket with the immutable Customer audience.
    #
    # Native Communication DocPerm may deny portal users even when
    # they can read the parent ticket. Do not broaden native
    # Communication permissions or generic list access.
    visible_names = set(candidates)

    activities = helpdesk_api.get_ticket_activities(ticket)

    return project_customer_activities(
        activities,
        visible_names,
        attachment_routes=_customer_attachment_routes(ticket, activities, visible_names),
    )


@frappe.whitelist()
def get_one(name: str, is_customer_portal=False):
    """Return ticket details according to the authenticated actor.

    The client-supplied is_customer_portal value is never used
    to determine access or response visibility.
    """
    from telephony.customer_communication_privacy import (
        get_current_actor_access,
    )
    from telephony.customer_communication_projection import (
        project_customer_ticket_detail,
    )

    _require_ticket_read(name)

    access = get_current_actor_access(name)

    if (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
    ):
        from telephony.managed_ticket_evidence import submission_evidence

        detail = helpdesk_api.get_one(name, is_customer_portal=False)
        evidence = submission_evidence(name)
        if evidence is not None:
            detail["managed_submission"] = evidence
        return detail

    if not (
        access["actor_kind"] == "customer"
        and access["ticket_read_allowed"]
        and access["is_ticket_customer"]
    ):
        frappe.throw(
            "Not permitted to view ticket details.",
            frappe.PermissionError,
        )

    detail = helpdesk_api.get_one(
        name,
        is_customer_portal=True,
    )

    result = project_customer_ticket_detail(
        detail,
        visible_communication_names=(),
        viewer_email=frappe.session.user,
    )

    from telephony.customer_ticket_followup import customer_followup_availability

    result["portal_followup"] = customer_followup_availability(frappe.get_doc("HD Ticket", name))
    result.update(get_ticket_activities(name))

    return result


@frappe.whitelist()
def get_ticket_assignees(ticket: str):
    from telephony.customer_communication_privacy import (
        get_current_actor_access,
    )

    _require_ticket_read(ticket)

    access = get_current_actor_access(ticket)

    if (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
    ):
        return helpdesk_api.get_ticket_assignees(ticket)

    if (
        access["actor_kind"] == "customer"
        and access["ticket_read_allowed"]
        and access["is_ticket_customer"]
    ):
        return "[]"

    frappe.throw(
        "Not permitted to view ticket assignees.",
        frappe.PermissionError,
    )


@frappe.whitelist()
def get_ticket_contact(ticket: str):
    from telephony.customer_communication_privacy import (
        get_current_actor_access,
    )

    _require_ticket_read(ticket)

    access = get_current_actor_access(ticket)

    if (
        access["actor_kind"] == "internal"
        and access["ticket_read_allowed"]
    ):
        return helpdesk_api.get_ticket_contact(ticket)

    if (
        access["actor_kind"] == "customer"
        and access["ticket_read_allowed"]
        and access["is_ticket_customer"]
    ):
        viewer = frappe.session.user

        return {
            "name": viewer,
            "email_id": viewer,
            "image": None,
        }

    frappe.throw(
        "Not permitted to view ticket contact.",
        frappe.PermissionError,
    )


@frappe.whitelist()
def get_recent_similar_tickets(ticket: str):
    _require_ticket_read(ticket)

    result = helpdesk_api.get_recent_similar_tickets(ticket)

    return {
        **result,
        "recent_tickets": _filter_readable_tickets(
            result.get("recent_tickets")
        ),
        "similar_tickets": _filter_readable_tickets(
            result.get("similar_tickets")
        ),
    }

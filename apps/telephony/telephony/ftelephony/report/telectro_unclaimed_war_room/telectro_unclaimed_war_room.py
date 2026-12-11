import frappe
from frappe import _
from frappe.permissions import has_permission

from telephony.customer_communication_privacy import (
    classify_actor_roles,
    current_roles,
)
from telephony.customer_followup_notifications import ESCALATION_ROLES


ALLOWED_ROLES = {
    "System Manager",
    "Pilot Admin",
    "TELECTRO-POC Role - Tech",
    "TELECTRO-POC Role - Coordinator Ops",
    "TELECTRO-POC Role - Supervisor Governance",
}


def _require_access():
    user = frappe.session.user

    if user == "Administrator":
        return

    roles = set(frappe.get_roles(user) or [])

    if not roles.intersection(ALLOWED_ROLES):
        frappe.throw(
            _("You are not allowed to view the unclaimed ticket war room."),
            frappe.PermissionError,
        )


def _can_review_reopening_exceptions(viewer):
    """Require current, unambiguous internal coordination authority."""
    if viewer in {"Administrator", "Guest"}:
        return False

    if not ESCALATION_ROLES.intersection(frappe.get_roles(viewer) or ()):
        return False

    account = frappe.db.get_value(
        "User",
        viewer,
        ["enabled", "user_type"],
        for_update=True,
        wait=False,
    )
    if account != (1, "System User"):
        return False

    roles = current_roles(viewer, for_update=True, wait=False)

    return bool(
        ESCALATION_ROLES.intersection(roles)
        and classify_actor_roles(roles) == "internal"
        and "TELECTRO-POC Role- Partner Creator" not in roles
    )


def execute(filters=None):
    _require_access()
    viewer = frappe.session.user
    can_review_exceptions = _can_review_reopening_exceptions(viewer)

    columns = [
        {
            "label": "Ticket",
            "fieldname": "ticket",
            "fieldtype": "Link",
            "options": "HD Ticket",
            "width": 110,
        },
        {
            "label": "Subject",
            "fieldname": "subject",
            "fieldtype": "Data",
            "width": 300,
        },
        {
            "label": "Team",
            "fieldname": "team",
            "fieldtype": "Data",
            "width": 140,
        },
        {
            "label": "Service Area",
            "fieldname": "service_area",
            "fieldtype": "Data",
            "width": 130,
        },
        {
            "label": "Idle (min)",
            "fieldname": "idle_minutes",
            "fieldtype": "Int",
            "width": 90,
        },
        {
            "label": "Last Updated",
            "fieldname": "modified",
            "fieldtype": "Datetime",
            "width": 170,
        },
        {
            "label": "Created",
            "fieldname": "creation",
            "fieldtype": "Datetime",
            "width": 170,
        },
    ]

    if can_review_exceptions:
        columns.append({
            "label": _("Reopening Exception"),
            "fieldname": "reopening_exception",
            "fieldtype": "Data",
            "width": 200,
        })

    rows = frappe.db.sql(
        """
        SELECT
            ticket.name AS ticket,
            ticket.subject,
            ticket.agent_group AS team,
            ticket.custom_service_area AS service_area,
            TIMESTAMPDIFF(
                MINUTE,
                ticket.modified,
                NOW()
            ) AS idle_minutes,
            ticket.modified,
            ticket.creation,
            CASE WHEN %s THEN (
                SELECT reopening.empty_notification_pool
                FROM `tabTELECTRO Ticket Reopening Event` reopening
                WHERE reopening.ticket = CAST(ticket.name AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
                ORDER BY reopening.reopened_at DESC, reopening.creation DESC, reopening.name DESC
                LIMIT 1
            ) END AS empty_notification_pool
        FROM `tabHD Ticket` ticket
        WHERE ticket.status = 'Open'
          AND COALESCE(
              ticket.custom_fulfilment_party,
              ''
          ) = 'Telectro'
          AND COALESCE(
              ticket._assign,
              ''
          ) IN ('', '[]')
          AND NOT EXISTS (
              SELECT 1
              FROM `tabToDo` assignment
              WHERE assignment.reference_type = 'HD Ticket'
                AND assignment.reference_name = ticket.name
                AND assignment.status = 'Open'
          )
        ORDER BY TIMESTAMPDIFF(
            MINUTE,
            ticket.modified,
            NOW()
        ) DESC
        """,
        (int(can_review_exceptions),),
        as_dict=True,
    )

    for row in rows:
        if row.pop("empty_notification_pool") and has_permission(
            "HD Ticket", ptype="read", doc=row.ticket, user=viewer, raise_exception=False,
        ):
            row.reopening_exception = _("No eligible Technician at reopening")
    return columns, rows

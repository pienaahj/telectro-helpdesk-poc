"""Capture the initial Portal pool after native Ticket creation has finished."""

import json

import frappe

from telephony.authority_state import _require_root
from telephony.task_notification_outbox import INTENT_DOCTYPE, capture_task_notification_intent
from telephony.task_notification_policy import INITIAL_ARRIVAL
from telephony.telectro_notifications import _create_notification_log

ARRIVAL_ROUTE_FIELDS = (
    "custom_service_area", "agent_group", "email_account", "custom_site_group",
    "custom_customer", "custom_fulfilment_party", "custom_fulfilment_partner",
)
_APPROVED_ROUTES = {("Routing", "Routing"), ("PABX", "PABX")}


def arrival_context(ticket, identity, open_todos):
    if (
        ticket.custom_intake_method != "Portal" or not ticket.via_customer_portal
        or ticket.status != "Open" or ticket.status_category != "Open"
        or ticket.custom_fulfilment_party != "Telectro" or ticket.custom_fulfilment_partner
        or (ticket.custom_service_area, ticket.agent_group) not in _APPROVED_ROUTES
        or ticket.get("ticket_split_from") or ticket.get("amended_from")
        or ticket.feedback or ticket.feedback_rating or open_todos
        or ticket.get("_assign") not in (None, "", "[]")
        or identity["resolution"] or identity["reopening"]
    ):
        return None
    route = {field: ticket.get(field) or "" for field in ARRIVAL_ROUTE_FIELDS}
    return json.dumps({"episode": identity, "route": route}, sort_keys=True)


def initial_event_id(ticket):
    # The outbox key also includes the exact Ticket name and action.
    return f"initial-arrival:{ticket.creation}"


def _capture_initial_arrival(created_ticket, actor):
    from telephony.task_notification_email_authority import episode, initial_pool_staff_with_read
    from telephony.customer_followup_notifications import _pool_members
    from telephony.telectro_ticket_edit_guard import TECH_ROLE

    _require_root()
    ticket = frappe.get_doc("HD Ticket", created_ticket.name, for_update=True)
    if str(ticket.creation) != str(created_ticket.creation) or ticket.owner != actor:
        raise frappe.ValidationError("Could not verify the newly created Portal Ticket.")
    if (ticket.custom_service_area, ticket.agent_group) not in _APPROVED_ROUTES:
        return

    identity, _, open_todos, _ = episode(ticket)
    context = arrival_context(ticket, identity, open_todos)
    if context is None:
        return

    event_id = initial_event_id(ticket)
    members = _pool_members(ticket)
    recipient_roles = initial_pool_staff_with_read(ticket)
    for recipient in sorted(members):
        if TECH_ROLE not in recipient_roles(recipient):
            continue
        intent = capture_task_notification_intent(
            ticket=ticket.name, action=INITIAL_ARRIVAL, event_id=event_id,
            recipient=recipient, actor_user=actor, email_context=context,
        )
        if not intent["created"]:
            continue
        log = _create_notification_log(
            doc=ticket, for_user=recipient, actor_user=actor, in_app_only=True, generic=True,
            action_text="New Ticket is ready to claim",
            email_intro="Review this new Ticket and claim it if it is still unassigned.",
        )
        frappe.db.set_value(INTENT_DOCTYPE, intent["event_key"], {
            "in_app_status": "Created",
            "notification_log": log,
        })

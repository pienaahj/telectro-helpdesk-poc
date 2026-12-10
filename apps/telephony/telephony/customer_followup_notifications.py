"""Capture existing Task Notification Intents for approved Portal follow-ups."""

import json

import frappe

from telephony.authority_state import _require_root
from telephony.customer_communication_privacy import classify_actor_roles, current_roles
from telephony.task_notification_outbox import INTENT_DOCTYPE, capture_task_notification_intent
from telephony.telectro_notifications import _create_notification_log


def _current_recipients(ticket):
    # The accountable owner exists only where the open ToDo and Ticket mirror agree.
    todos = frappe.db.get_values(
        "ToDo", {"reference_type": "HD Ticket", "reference_name": ticket.name, "status": "Open"},
        "allocated_to", pluck=True, for_update=True,
    )
    try:
        mirror = json.loads(ticket.get("_assign") or "[]")
    except (ValueError, TypeError):
        mirror = []
    recipients = set(todos) if len(todos) == 1 and mirror == todos else set()
    recipients.update(frappe.db.get_values(
        "DocShare", {
            "share_doctype": "HD Ticket", "share_name": ticket.name, "read": 1, "everyone": 0,
        },
        "user", pluck=True, for_update=True,
    ))
    return sorted(recipients - {None, "", "Administrator", "Guest"})


def capture_followup_notifications(ticket, communication, actor, *, reopened):
    """Persist one obligation per eligible current staff member within the follow-up."""
    _require_root()
    action = "customer_reopen" if reopened else "customer_followup"
    for recipient in _current_recipients(ticket):
        account = frappe.db.get_value("User", recipient, ["enabled", "user_type"], for_update=True)
        roles = current_roles(recipient, for_update=True)
        if (
            account == (1, "System User")
            and classify_actor_roles(roles) == "internal"
            and ticket.has_permission("read", user=recipient)
        ):
            # Fail the request if capture fails. The same submission can then
            # retry atomically, with no lost obligation or partial follow-up.
            intent = capture_task_notification_intent(
                ticket=ticket.name, action=action, event_id=communication,
                recipient=recipient, actor_user=actor,
            )
            if intent["created"]:
                # Frappe Alert logs provide an in-app notification and never
                # trigger the framework's implicit Notification Log email.
                log = _create_notification_log(
                    doc=ticket, for_user=recipient, actor_user=actor,
                    action_text="reopened" if reopened else "added information to",
                    email_intro="A Customer reopened your Ticket." if reopened
                    else "A Customer added information to your Ticket.",
                )
                frappe.db.set_value(INTENT_DOCTYPE, intent["event_key"], {
                    "in_app_status": "Created",
                    "notification_log": log,
                })

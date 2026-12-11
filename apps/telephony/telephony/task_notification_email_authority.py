"""Current authority and episode binding for Portal task notification email."""

import json
from contextlib import contextmanager

import frappe
from helpdesk.utils import get_customer

from telephony.customer_followup_notifications import (
    ESCALATION,
    ESCALATION_ROLES,
    POOL,
    _accountable_owner,
    _can_read_pool_ticket,
    _pool_members,
    _read_shares,
    _recipient_key,
    _staff_roles,
)
from telephony.email02_clarification import is_single_address
from telephony.partner_identity import get_enabled_partner_names_for_user
from telephony.task_notification_policy import task_notification_event_key
from telephony.telectro_ticket_edit_guard import TECH_ROLE
from telephony.ticket_correspondence import _atomic_writes
from telephony.ticket_reopening_evidence import REOPENING, RESOLUTION

OWNER_ACTIONS = frozenset({"customer_followup", "customer_reopen"})
ACTIONS = OWNER_ACTIONS | {POOL, ESCALATION}

_SUPPORTED_TICKET_INDEX_SQL = {
    "ticket": "FORCE INDEX (`ticket`)",
    "ticket_index": "FORCE INDEX (`ticket_index`)",
}


def _ticket_index_sql():
    index = frappe.db.get_column_index(
        "tabTELECTRO Task Notification Intent",
        "ticket",
        unique=False,
    )
    if not index:
        raise frappe.ValidationError(
            "TELECTRO Task Notification Intent has no supported ticket index for email retirement."
        )
    name = str(index.get("Key_name") or "")
    try:
        position = int(index.get("Seq_in_index") or 0)
    except (TypeError, ValueError):
        position = 0
    if (
        name not in _SUPPORTED_TICKET_INDEX_SQL
        or str(index.get("Column_name") or "") != "ticket"
        or position != 1
        or str(index.get("Index_type") or "").upper() != "BTREE"
        or index.get("Sub_part") not in (None, "")
        or index.get("Ignored") not in (None, "NO")
    ):
        raise frappe.ValidationError(
            "TELECTRO Task Notification Intent ticket index is not suitable for email retirement."
        )
    return _SUPPORTED_TICKET_INDEX_SQL[name]


def episode(ticket):
    """Read protected lifecycle and assignment anchors after taking the Ticket lock."""
    filters = {"ticket": str(ticket.name)}
    todos = frappe.db.get_values(
        "ToDo", {"reference_type": "HD Ticket", "reference_name": str(ticket.name)},
        ["name", "status", "allocated_to"], as_dict=True, order_by="creation desc, name desc",
        for_update=True,
    )
    reopening = frappe.db.get_value(
        REOPENING, filters, ["name", "communication", "empty_notification_pool"],
        as_dict=True, order_by="reopened_at desc, creation desc, name desc", for_update=True,
    )
    resolution = frappe.db.get_value(RESOLUTION, filters, "name", order_by="name desc", for_update=True)
    open_todos = [row for row in todos if row.status == "Open"]
    owner = _accountable_owner([row.allocated_to for row in open_todos], ticket.get("_assign"))
    identity = {
        "ticket_creation": str(ticket.creation),
        "resolution": resolution,
        "reopening": reopening.name if reopening else None,
        "last_todo": todos[0].name if todos else None,
        "owner_todo": open_todos[0].name if owner else None,
        "team": ticket.agent_group,
    }
    return identity, reopening, open_todos, owner


def capture_context(ticket):
    identity, _, _, _ = episode(ticket)
    return json.dumps(identity, sort_keys=True)


def _current_staff(user):
    if user in {"", "guest", "administrator"}:
        return set()
    roles = _staff_roles(user, for_pool=True)
    if (
        roles and "TELECTRO-POC Role- Partner Creator" not in roles
        and not get_customer(user) and not get_enabled_partner_names_for_user(user)
    ):
        return roles
    return set()


def authorized_address(intent, ticket):
    """Return the single verified address, or None for a stale obligation."""
    if (
        not ticket or ticket.custom_intake_method != "Portal" or ticket.status != "Open"
        or ticket.status_category != "Open" or ticket.feedback or ticket.feedback_rating
        or ticket.custom_fulfilment_party != "Telectro" or intent.in_app_status != "Created"
        or intent.email_queue or intent.action not in ACTIONS
    ):
        return None

    user = _recipient_key(intent.recipient)
    if user != intent.recipient or intent.name != intent.event_key or intent.name != task_notification_event_key(
        ticket=intent.ticket, action=intent.action, event_id=intent.event_id, recipient=user,
    ):
        return None
    source = frappe.db.get_value(
        "Communication", intent.event_id,
        ["reference_doctype", "reference_name", "sent_or_received", "custom_telectro_audience", "sender", "message_id"],
        as_dict=True, for_update=True,
    )
    if (
        not source or source.reference_doctype != "HD Ticket" or str(source.reference_name) != str(ticket.name)
        or source.sent_or_received != "Received" or source.custom_telectro_audience != "Customer"
        or source.sender != intent.actor_user or not (source.message_id or "").startswith("portal-followup-")
    ):
        return None

    identity, reopening, open_todos, owner = episode(ticket)
    if intent.email_context != json.dumps(identity, sort_keys=True):
        return None
    if intent.action != "customer_followup" and (not reopening or reopening.communication != intent.event_id):
        return None

    shares = _read_shares(ticket)
    named = {_recipient_key(recipient) for recipient, everyone in shares if not everyone}
    everyone = any(flag for _, flag in shares)

    def can_read(recipient):
        return _can_read_pool_ticket(ticket, recipient, currently_shared=recipient in named or everyone)

    roles = _current_staff(user)
    if not roles or not can_read(user):
        return None

    if intent.action in OWNER_ACTIONS:
        eligible = user == _recipient_key(owner) and TECH_ROLE in roles and user in _pool_members(ticket)
    elif open_todos or ticket.get("_assign") not in (None, "", "[]"):
        eligible = False
    elif intent.action == POOL:
        eligible = TECH_ROLE in roles and user in _pool_members(ticket)
    else:
        eligible = (
            user in named and bool(roles & ESCALATION_ROLES) and reopening.empty_notification_pool
            and not any(
                TECH_ROLE in _current_staff(member) and can_read(member)
                for member in sorted(_pool_members(ticket))
            )
        )
    if not eligible:
        return None

    email = frappe.db.get_value("User", user, "email", for_update=True, wait=False)
    if is_single_address(email) and email.casefold() == user:
        return email
    return None


def leaves_open_status(values):
    return values.get("status", "Open") != "Open" or values.get("status_category", "Open") != "Open"


@contextmanager
def retire_open_episode(ticket, values):
    """Close outstanding obligations atomically when a Portal Ticket leaves Open."""
    if not leaves_open_status(values) or frappe.db.get_value(
        "HD Ticket", ticket, ["custom_intake_method", "status", "status_category"], for_update=True,
    ) != ("Portal", "Open", "Open"):
        yield
        return

    with _atomic_writes():
        yield
        current = frappe.db.get_value(
            "HD Ticket", ticket, ["status", "status_category"], as_dict=True, for_update=True,
        )
        if current and leaves_open_status(current):
            forced_index = _ticket_index_sql()
            frappe.db.sql(
                f"""
                UPDATE `tabTELECTRO Task Notification Intent` {forced_index}
                SET status = 'Completed', email_status = 'Suppressed', next_attempt_at = NULL,
                    last_error = 'Ticket left the Open episode', modified = NOW(), modified_by = %(actor)s
                WHERE ticket = %(ticket)s AND action IN %(actions)s AND COALESCE(email_context, '') <> ''
                  AND status IN ('Pending', 'Retry', 'Processing') AND email_status IN ('Pending', 'Retry')
                """,
                {"ticket": str(ticket), "actions": tuple(sorted(ACTIONS)), "actor": frappe.session.user},
            )

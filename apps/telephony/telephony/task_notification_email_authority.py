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
from telephony.initial_portal_arrival import ARRIVAL_ROUTE_FIELDS, arrival_context, initial_event_id
from telephony.task_notification_policy import INITIAL_ARRIVAL, task_notification_event_key
from telephony.telectro_ticket_edit_guard import TECH_ROLE
from telephony.ticket_correspondence import _atomic_writes
from telephony.ticket_reopening_evidence import REOPENING, RESOLUTION

OWNER_ACTIONS = frozenset({"customer_followup", "customer_reopen"})
FOLLOWUP_ACTIONS = OWNER_ACTIONS | {POOL, ESCALATION}
ACTIONS = FOLLOWUP_ACTIONS | {INITIAL_ARRIVAL}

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


def _current_staff(user, *, lock_memberships=False):
    if user in {"", "guest", "administrator"}:
        return set()
    roles = _staff_roles(user, for_pool=True)
    if not roles or "TELECTRO-POC Role- Partner Creator" in roles:
        return set()
    if lock_memberships:
        from telephony.ticket_intake_method import _portal_customers

        customers = _portal_customers(user, for_update=True)
    else:
        customers = get_customer(user)
    if customers or get_enabled_partner_names_for_user(user, for_update=lock_memberships):
        return set()
    return roles


def initial_pool_staff_with_read(ticket):
    shares = _read_shares(ticket)
    named = {_recipient_key(recipient) for recipient, everyone in shares if not everyone}
    everyone = any(flag for _, flag in shares)

    def roles_with_read(user):
        roles = _current_staff(user, lock_memberships=True)
        if roles and _can_read_pool_ticket(ticket, user, currently_shared=user in named or everyone):
            return roles
        return set()

    return roles_with_read


def _current_address(user):
    email = frappe.db.get_value("User", user, "email", for_update=True, wait=False)
    if is_single_address(email) and email.casefold() == user:
        return email
    return None


def _authorized_initial_arrival(intent, ticket, user):
    identity, _, open_todos, _ = episode(ticket)
    context = arrival_context(ticket, identity, open_todos)
    if (
        context is None or intent.email_context != context
        or intent.event_id != initial_event_id(ticket) or intent.actor_user != ticket.owner
        or user not in _pool_members(ticket)
        or TECH_ROLE not in initial_pool_staff_with_read(ticket)(user)
    ):
        return None
    return _current_address(user)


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
    if intent.action == INITIAL_ARRIVAL:
        return _authorized_initial_arrival(intent, ticket, user)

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

    return _current_address(user)


def leaves_open_status(values):
    return values.get("status", "Open") != "Open" or values.get("status_category", "Open") != "Open"


def _retire_unsent(ticket, actions, reason):
    forced_index = _ticket_index_sql()
    frappe.db.sql(
        f"""
        UPDATE `tabTELECTRO Task Notification Intent` {forced_index}
        SET status = 'Completed', email_status = 'Suppressed', next_attempt_at = NULL,
            last_error = %(reason)s, modified = NOW(), modified_by = %(actor)s
        WHERE ticket = %(ticket)s AND action IN %(actions)s AND COALESCE(email_context, '') <> ''
          AND status IN ('Pending', 'Retry', 'Processing') AND email_status IN ('Pending', 'Retry')
        """,
        {"ticket": str(ticket), "actions": tuple(sorted(actions)), "reason": reason, "actor": frappe.session.user},
    )


def retire_initial_arrival_on_claim(ticket):
    """The caller has acquired ownership under the Ticket lock."""
    if frappe.db.get_value("HD Ticket", ticket, "custom_intake_method", for_update=True) == "Portal":
        _retire_unsent(ticket, {INITIAL_ARRIVAL}, "Ticket was claimed")


@contextmanager
def retire_open_episode(ticket, values):
    """Retire email in the same transaction as a persisted status or route change."""
    route_fields = tuple(field for field in ARRIVAL_ROUTE_FIELDS if field in values)
    if not route_fields and not leaves_open_status(values):
        yield
        return
    fields = ("custom_intake_method", "status", "status_category", *route_fields)
    before = frappe.db.get_value("HD Ticket", ticket, fields, as_dict=True, for_update=True)
    if not before or before.custom_intake_method != "Portal" or leaves_open_status(before):
        yield
        return

    route_changed = any((values[field] or "") != (before[field] or "") for field in route_fields)
    if not route_changed and not leaves_open_status(values):
        yield
        return

    with _atomic_writes():
        yield
        current = frappe.db.get_value("HD Ticket", ticket, fields, as_dict=True, for_update=True)
        if current and leaves_open_status(current):
            _retire_unsent(ticket, ACTIONS, "Ticket left the Open episode")
        elif current and any((current[field] or "") != (before[field] or "") for field in route_fields):
            _retire_unsent(ticket, {INITIAL_ARRIVAL}, "Initial Ticket route changed")

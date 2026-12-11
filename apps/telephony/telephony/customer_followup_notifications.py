"""Capture Task Notification Intents for authorized Portal follow-ups."""

import json

import frappe
from frappe.permissions import has_permission

from telephony.authority_state import _require_root
from telephony.customer_communication_privacy import classify_actor_roles, current_roles
from telephony.service_coverage import get_matching_coverage_rows_for_ticket
from telephony.task_notification_outbox import INTENT_DOCTYPE, capture_task_notification_intent
from telephony.telectro_notifications import _create_notification_log
from telephony.telectro_ticket_edit_guard import TECH_ROLE

POOL = "customer_reopen_pool"
ESCALATION = "customer_reopen_escalation"
ESCALATION_ROLES = frozenset({
    "TELECTRO-POC Role - Coordinator Ops",
    "TELECTRO-POC Role - Supervisor Governance",
})
_LEGACY_PARTNER_CREATOR = "TELECTRO-POC Role- Partner Creator"


def _recipient_key(user):
    return (user or "").strip().casefold()


def _open_assignees(ticket):
    return frappe.db.get_values(
        "ToDo", {"reference_type": "HD Ticket", "reference_name": ticket.name, "status": "Open"},
        "allocated_to", pluck=True, for_update=True,
    )


def _accountable_owner(todos, mirror):
    # The accountable owner exists only where the open ToDo and Ticket mirror agree.
    try:
        parsed = json.loads(mirror or "[]")
    except (ValueError, TypeError):
        return None
    return todos[0] if len(todos) == 1 and parsed == todos else None


def _read_shares(ticket):
    return frappe.db.get_values("DocShare", {
        "share_doctype": "HD Ticket", "share_name": ticket.name, "read": 1,
    }, ["user", "everyone"], for_update=True)


def _pool_members(ticket):
    team = ticket.agent_group
    if not team or not frappe.db.get_value("HD Team", team, "name", for_update=True, wait=False):
        return set()
    members = frappe.db.get_values("HD Team Member", {
        "parent": team, "parenttype": "HD Team", "parentfield": "users",
    }, "user", pluck=True, for_update=True, wait=False, order_by="name")
    coverage = get_matching_coverage_rows_for_ticket(ticket, for_update=True)
    covered = {_recipient_key(row.user) for row in coverage} if coverage else None
    return {_recipient_key(user) for user in members if covered is None or _recipient_key(user) in covered}


def _staff_roles(user, *, for_pool):
    # Claim can already hold the recipient's User row while waiting for a Team
    # row on another Ticket. A busy identity read here must abort and retry.
    account = frappe.db.get_value(
        "User", user, ["enabled", "user_type"], for_update=True, wait=not for_pool,
    )
    if account != (1, "System User"):
        return set()
    roles = current_roles(user, for_update=True, wait=not for_pool)
    return roles if classify_actor_roles(roles) == "internal" else set()


def _can_read_pool_ticket(ticket, user, *, currently_shared):
    # The pinned Helpdesk controller uses the session principal for its team
    # lookup even when passed a user. Scope that lookup to the recipient and
    # restore the request principal before making any authority writes.
    session = frappe.local.session
    frappe.local.session = frappe._dict(session, user=user)
    try:
        # Frappe's read-share fallback uses a repeatable-read snapshot.
        # Apply the same fallback using the locked share rows instead.
        return has_permission(
            "HD Ticket", ptype="read", doc=ticket, user=user, raise_exception=False,
            ignore_share_permissions=True,
        ) or currently_shared
    finally:
        frappe.local.session = session


def _capture(ticket, communication, actor, recipients):
    if not recipients:
        return

    from telephony.task_notification_email_authority import capture_context

    email_context = capture_context(ticket)
    for recipient, action in recipients.items():
        intent = capture_task_notification_intent(
            ticket=ticket.name, action=action, event_id=communication,
            recipient=recipient, actor_user=actor, email_context=email_context,
        )
        if not intent["created"]:
            continue
        if action == POOL:
            content = {
                "action_text": "Reopened Ticket is ready to claim",
                "email_intro": "Review this reopened Ticket and claim it if it is still unassigned.",
                "generic": True,
            }
        elif action == ESCALATION:
            content = {
                "action_text": "Reopened Ticket needs coordination",
                "email_intro": "Review this reopened Ticket and coordinate ownership. No eligible Technician was available at reopening.",
                "generic": True,
            }
        else:
            reopened = action == "customer_reopen"
            content = {
                "action_text": "reopened" if reopened else "added information to",
                "email_intro": "A Customer reopened your Ticket." if reopened
                else "A Customer added information to your Ticket.",
            }
        log = _create_notification_log(
            doc=ticket, for_user=recipient, actor_user=actor, in_app_only=True, **content,
        )
        frappe.db.set_value(INTENT_DOCTYPE, intent["event_key"], {
            "in_app_status": "Created",
            "notification_log": log,
        })


def capture_followup_notifications(ticket, communication, actor, *, reopened):
    """Persist current recipients and return whether this reopening found an empty pool."""
    _require_root()
    todos = _open_assignees(ticket)
    mirror = ticket.get("_assign")
    unassigned_reopening = (
        reopened and ticket.status == "Open" and ticket.custom_fulfilment_party == "Telectro"
        and not todos and mirror in (None, "", "[]")
    )
    shares = _read_shares(ticket)
    named = {_recipient_key(user) for user, everyone in shares if not everyone}
    shared_with_everyone = any(everyone for _, everyone in shares)
    owner = _recipient_key(_accountable_owner(todos, mirror))
    members = _pool_members(ticket) if unassigned_reopening else set()

    ordinary = "customer_reopen" if reopened else "customer_followup"
    recipients = {}
    escalation = []
    pool_found = False
    for user in sorted((named | {owner} | members) - {"", "administrator", "guest"}):
        roles = _staff_roles(user, for_pool=unassigned_reopening)
        if not roles:
            continue
        if unassigned_reopening and _LEGACY_PARTNER_CREATOR not in roles:
            technician = user in members and TECH_ROLE in roles
            coordinator = user in named and roles & ESCALATION_ROLES
            if (technician or coordinator) and _can_read_pool_ticket(
                ticket, user, currently_shared=user in named or shared_with_everyone,
            ):
                if technician:
                    recipients[user] = POOL
                    pool_found = True
                    continue
                escalation.append(user)
        if (user in named or user == owner) and ticket.has_permission("read", user=user):
            recipients[user] = ordinary

    empty_pool = unassigned_reopening and not pool_found
    if empty_pool:
        for user in escalation:
            recipients[user] = ESCALATION

    _capture(ticket, communication, actor, dict(sorted(recipients.items())))
    return empty_pool

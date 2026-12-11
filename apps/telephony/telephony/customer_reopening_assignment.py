"""Restore accountable ownership inside an authorized Customer reopening."""

import json

import frappe

from telephony.authority_state import _require_root
from telephony.customer_communication_privacy import classify_actor_roles, current_roles
from telephony.service_coverage import get_matching_coverage_rows_for_ticket
from telephony.telectro_assign_sync import _close_todo, _mirror_assign
from telephony.telectro_claim import _assignment_history_capture_enabled, _normalize_assignment
from telephony.telectro_ticket_edit_guard import TECH_ROLE
from telephony.time_booking_assignment_capture import _active_episodes
from telephony.time_booking_assignment_history import DOCTYPE as ASSIGNMENT_HISTORY


def _eligible(ticket, user):
    team = ticket.agent_group
    if ticket.custom_fulfilment_party != "Telectro" or not team:
        return False
    account = frappe.db.get_value("User", user, ["enabled", "user_type"], for_update=True)
    if account != (1, "System User"):
        return False
    roles = current_roles(user, for_update=True)
    if TECH_ROLE not in roles or classify_actor_roles(roles) != "internal":
        return False
    if not frappe.db.get_value("HD Team", team, "name", for_update=True):
        return False
    if not frappe.db.get_value("HD Team Member", {
        "parent": team, "parenttype": "HD Team", "parentfield": "users", "user": user,
    }, "name", for_update=True):
        return False
    coverage = get_matching_coverage_rows_for_ticket(ticket, for_update=True)
    if coverage and all(row.user != user for row in coverage):
        return False
    return ticket.has_permission("read", user=user)


def _open_todos(ticket):
    return frappe.db.get_values("ToDo", {
        "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
    }, ["name", "allocated_to"], as_dict=True, for_update=True, order_by=None)


def prepare_reopening_assignment(ticket):
    """Retire any live assignment left on a legacy Resolved Ticket."""
    _require_root()
    name = str(ticket.name)
    for todo in _open_todos(name):
        _close_todo(todo.name)
    if ticket.get("_assign") != "[]":
        _mirror_assign(name, [])
        ticket._assign = "[]"


def restore_reopening_assignment(ticket, resolution):
    _require_root()
    name = str(ticket.name)
    if _open_todos(name) or ticket.get("_assign") not in (None, "", "[]"):
        raise frappe.ValidationError("Customer reopening could not establish an unassigned Ticket.")
    capture_enabled = _assignment_history_capture_enabled()
    # Earlier terminal saves may have left an active booking episode even with
    # capture now disabled. Neither restoration nor pool fallback can adopt it.
    if (capture_enabled or frappe.db.table_exists(ASSIGNMENT_HISTORY, cached=False)) and _active_episodes(name):
        raise frappe.ValidationError("Customer reopening found an active Time Booking assignment episode.")

    if not resolution or resolution.accountability != "Assigned":
        return
    technician = resolution.accountable_technician
    if not technician or not _eligible(ticket, technician):
        return

    if capture_enabled:
        # Claim's recorder requires an authorized System User principal.
        raise frappe.ValidationError("Customer reopening cannot restore assignment while Time Booking capture is enabled.")

    _normalize_assignment(name, technician, locked_todos=[])
    todos = _open_todos(name)
    mirror = frappe.db.get_value("HD Ticket", name, "_assign", for_update=True)
    if len(todos) != 1 or todos[0].allocated_to != technician or mirror != json.dumps([technician]):
        raise frappe.ValidationError("Customer reopening could not restore the accountable Technician.")
    ticket._assign = mirror

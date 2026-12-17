import json

import frappe
from frappe import _

from telephony.permissions import INTERNAL_BYPASS_ROLES
from telephony.telectro_assign_sync import TERMINAL_TICKET_STATUSES


TECH_ROLE = "TELECTRO-POC Role - Tech"


def _parse_assign_users(assign_val) -> list[str]:
    if not assign_val:
        return []
    if isinstance(assign_val, list):
        return [str(x).strip() for x in assign_val if str(x).strip()]
    if not isinstance(assign_val, str):
        return []
    s = assign_val.strip()
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def _ordinary_technician(roles):
    user = frappe.session.user
    if user == "Administrator":
        return False

    roles = set(roles if roles is not None else (frappe.get_roles(user) or []))
    return TECH_ROLE in roles and not roles.intersection(INTERNAL_BYPASS_ROLES)


def _require_assignment_rights(assignment):
    assignees = _parse_assign_users(assignment)
    if assignees and frappe.session.user not in assignees:
        frappe.throw(
            _("You may only edit tickets that are in the pool or assigned to you."),
            frappe.PermissionError,
        )


def validate_ticket_edit_rights(doc, method=None, *, roles=None):
    """Enforce the generic save boundary against the current locked ticket."""
    if not _ordinary_technician(roles) or doc.is_new():
        return

    # Use the same parent-row lock as native saves and assignment transitions.
    # A regular read could see an older Open state under repeatable read.
    persisted = frappe.db.get_value(
        "HD Ticket", doc.name, ["status", "_assign"], for_update=True,
    )
    if not persisted or persisted[0] in TERMINAL_TICKET_STATUSES:
        frappe.throw(
            _("You may not directly edit a Resolved, Closed or Archived ticket."),
            frappe.PermissionError,
        )
    _require_assignment_rights(persisted[1])


def validate_ticket_assignment_rights(doc, *, roles=None, for_update=False):
    """Enforce pool and assignment authority for controlled operations.

    Communication, correspondence and recipient lookup reuse this policy.
    The generic save guard separately enforces terminal edit restrictions.
    """
    if _ordinary_technician(roles) and not doc.is_new():
        assignment = frappe.db.get_value("HD Ticket", doc.name, "_assign", for_update=for_update)
        _require_assignment_rights(assignment)
